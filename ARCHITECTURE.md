# Tollgate architecture

## Overview

Tollgate is a self-hosted, OpenAI-compatible LLM gateway: point any OpenAI SDK at it by
changing only `base_url`. It lets one set of provider keys be shared safely by many
tenants. Each tenant gets its own API keys, rate limits (RPM and TPM), monthly budget,
allowed models and a per-request usage ledger. A built-in dashboard lets admins run the
gateway and lets developers manage their own tenant's keys and usage.

[SPEC.md](SPEC.md) is the full design, [BENCHMARKS.md](BENCHMARKS.md) has the
measurements, and [DEPLOY.md](DEPLOY.md) covers running it on a server.

## Components

```mermaid
flowchart LR
    client["Client: any OpenAI SDK"]
    browser["Browser"]
    caddy["Caddy: HTTPS on 80/443"]

    subgraph gw["Gateway replicas: FastAPI + uvicorn, one process each"]
        api["/v1 API: chat completions, models"]
        dash["Dashboard: Jinja + HTMX pages, /admin and /me JSON APIs"]
    end

    redis[("Redis: key cache, admission Lua for auth + budget + RPM/TPM, circuit breakers, exact cache, login rate limit")]
    pg[("Postgres: tenants, api_keys, users, usage_events ledger")]
    providers["Providers: Gemini, OpenAI, OpenRouter or any OpenAI-compatible API, plus the mocks"]

    client --> caddy
    browser --> caddy
    caddy --> api
    caddy --> dash
    gw --> redis
    gw --> pg
    api --> providers
```

- **One application.** The API and the dashboard are the same FastAPI app and image. The
  dashboard reads Postgres directly; it never calls the gateway's own HTTP API.
- **Stateless replicas.** All shared state lives in Redis and Postgres, so any number of
  gateway replicas can run behind a proxy: Caddy in production
  (`docker-compose.prod.yml`), or nginx for three replicas (`docker-compose.scale.yml`).
- **Providers come from config, keys from the environment.** `config/providers*.yaml`
  maps each model to its providers in priority order, with prices per 1M tokens.
  Provider keys are read only from environment variables.

## Request lifecycle

One `POST /v1/chat/completions` with a key that's already cached:

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as Gateway
    participant R as Redis
    participant P as Provider
    participant DB as Postgres

    rect rgb(255, 245, 230)
    Note over C,P: Hot path: everything the client waits for
    C->>G: POST /v1/chat/completions with Bearer tg_live_...
    Note over G: HMAC the key, read the body, estimate prompt tokens
    G->>R: ONE Lua call: key cache, budget, RPM, TPM reservation, breakers, exact-cache read
    R-->>G: admitted, or 401 / 402 budget / 429 rate limit
    G->>P: first route whose breaker is not open
    opt fails before the first byte
        G->>P: next route
    end
    P-->>G: SSE chunks
    G-->>C: each chunk forwarded as it arrives
    end

    rect rgb(232, 244, 255)
    Note over G,DB: Off the hot path: after the response
    G-)G: queue one usage event in memory
    G-)R: settle: reconcile TPM, add cost to month spend, count breaker success, store cache entry
    G-)DB: batched INSERT, ON CONFLICT (request_id) DO NOTHING
    end
```

- **One Redis round trip before the provider.** Authentication, budget, both rate limits,
  the breaker states and the exact-cache lookup all run in a single Lua script. A key
  that isn't cached adds one Postgres lookup and a separate admission call.
- **True passthrough.** SSE events are forwarded as they arrive. Tollgate always asks the
  provider for the final usage chunk, but forwards it only if the client asked for it.
- **Every request that reaches a provider produces exactly one usage event**:
  `success`, `provider_error`, `client_disconnect`, `gateway_shutdown` or
  `gateway_error`. It carries the provider's usage, or a tiktoken estimate when the
  provider never reported one (`usage_estimated`).
- **Settle and insert happen after the response.** Settle is one Redis call: it refunds
  or charges `actual - reserved` tokens and adds the cost (in integer micro-dollars) to
  the tenant's month-to-date spend. Events are inserted every 0.5 s or 200 events,
  whichever comes first.

Overhead, measured against the mock provider at 100 RPS with one CPU per replica: 2.61
ms p50 and 13.03 ms p99 non-streamed, and 1.13 ms p50 / 10.56 ms p99 added to the first
chunk when streamed ([BENCHMARKS.md](BENCHMARKS.md)).

## Concurrency and correctness

- **Why the checks are one atomic Lua script.** Replicas share one Redis. If a
  replica read the bucket and then wrote it back as two steps, two replicas could both
  read "1 left" and both admit. A Lua script runs atomically, so the read and the write
  can't interleave across replicas. Scripts use Redis server time (`TIME`), so replicas
  with skewed clocks agree.
- **The limit, exactly.**
  - **C1:** a tenant with `rpm_limit=100` gets 500 concurrent requests, all held at a
    barrier and released together just before admission. Exactly 100 succeed and 400
    get 429.
  - **C2:** the same burst, spread across 3 replicas behind nginx, stays within the same
    bound.
  - **C3:** TPM reservations whose sum would pass the limit are rejected. After
    reconciliation, the bucket balance equals `limit - actual_used`.
- **The ledger matches the provider.**
  - **C4:** after 10,000 requests, ledger totals equal the mock provider's own counters
    exactly, for every status but disconnected streams, which are bounded.
  - **Idempotent inserts:** they are keyed on `request_id`, so a retried batch never
    duplicates a row.
  - **Shutdown** waits for queued events and settles before closing.
- **Budget overshoot is bounded.** A request is admitted while month-to-date spend is
  below the budget; its cost is only known when it finishes. With K requests in flight
  when the budget is crossed, spend overshoots by less than K times the largest
  request's cost (`tests/concurrency/test_budget_overshoot.py`).
- **Fail closed.** If Redis is unreachable, requests get 503: never admitted unchecked
  (chaos test X4).

## Multi-tenancy and RBAC

- **A tenant is an isolated quota:**
  - RPM and TPM limits;
  - an optional monthly budget;
  - an optional list of allowed models;
  - its own API keys and cache entries.
- **API keys:**
  - A key (`tg_live_...`) is shown once, at creation.
  - Only `HMAC-SHA256(pepper, key)` is stored, with `KEY_PEPPER` living only in the
    gateway's environment, so a database leak yields no usable keys.
  - Revoking a key bumps the tenant's generation counter in Redis, so every replica stops
    accepting it at once.
- **Users are optional dashboard logins.** An `admin` runs the whole gateway; a
  `developer` belongs to exactly one tenant. The `ADMIN_TOKEN` bearer token also has
  full admin API access, for scripts.

| Can... | admin | developer |
|---|---|---|
| See every tenant, its spend, keys and usage | ✅ | own tenant only |
| Create tenants; change limits, budget, allowed models | ✅ | ❌ |
| Issue and revoke API keys | any tenant | own tenant, at most 10 active |
| Create developers, deactivate users, reset passwords | ✅ | ❌ |
| See provider circuit breakers | ✅ | ❌ |
| Usage reports by day, model or key | all tenants | own tenant |

## Dashboard and security

- **Sessions.** The session cookie (`tollgate_session`) is signed with `SESSION_SECRET`.
  It is HttpOnly, SameSite=Lax and Secure outside `DEV_MODE`, and expires 8 h after the
  last request. Each request reloads the user, so deactivating a user ends their session
  at once.
- **CSRF.** Every state-changing request authenticated by the cookie must send the
  session's CSRF token, in the `X-CSRF-Token` header (HTMX adds it) or as a form field.
  Bearer-token requests need none.
- **Login rate limit, before argon2.** A login is limited to 5 failures per client IP
  and email and 30 per IP, per 5 minutes. Redis counts the failures and is checked
  before any argon2 hash, so a flood can't burn CPU on password hashing. An unknown
  email still runs a dummy hash, so its timing doesn't reveal which accounts exist.
  Behind Caddy, the client IP comes from `X-Forwarded-For`, which Caddy overwrites with
  the real client IP so a client can't spoof it.
- **`/v1` is untouched.** The session middleware is wrapped so it skips `/v1/*`
  entirely: the API path has no cookies and no extra overhead.
- **No CDN.** htmx, Chart.js and Pico CSS are vendored into the package.

## Failover and circuit breakers

- **Failover only before the first byte.** A request that fails at a provider before any
  byte of its response moves to the next route. That covers a connect error, a timeout
  before the first byte, a 5xx, a 429, or a 401/403. Other 4xx are the client's errors
  and are relayed. Once the provider has sent anything, there is no retry: a broken
  stream ends with an error event, since the provider may already be billing it.
- **Breakers are shared.** Each provider's breaker lives in Redis, so every replica sees
  the same state. By default it opens when at least half of at least 20 attempts in
  10 s have failed. Requests then skip that provider for 30 s, after which exactly one
  request across all replicas probes it (half-open). Success closes the breaker; failure
  reopens it.
- **Routing adds no Redis call.** The admission script reads the breakers, and the
  settle call records the outcome.
- **Measured (B3):** with the primary killed at 200 RPS, no request failed in 5 runs.
  The primary's breaker opened about 6 s after the kill.
- **Live demo:** `scripts/demo_failover.py` takes the primary mock down and back up
  (see DEPLOY.md).

## Deployment topology

One server (DEPLOY.md, `docker-compose.prod.yml`), for example an EC2 instance with
2 GB of RAM plus swap:

```mermaid
flowchart LR
    internet["Internet"] -- "80, 443" --> caddy["caddy"]
    subgraph host["One server, Docker compose network"]
        caddy --> gateway["gateway"]
        gateway --> redis[("redis")]
        gateway --> postgres[("postgres")]
        gateway --> mocks["mock_provider, mock_provider_secondary"]
    end
    gateway --> gemini["Gemini API"]
```

- **Only Caddy publishes ports**, 80 and 443. Postgres, Redis, the mocks and the gateway
  are reachable only inside the compose network.
- **HTTPS without a domain.** `<public-ip-with-dashes>.sslip.io` resolves to the server,
  and Caddy gets a Let's Encrypt certificate for it automatically.
- **Secrets come only from `.env`**, written by `scripts/gen_env.sh`; compose refuses to
  start without them. The gateway runs with `DEV_MODE=false` and
  `TRUST_PROXY_HEADERS=true`.
- **Memory limits:**

  | Service | Limit |
  |---|---|
  | gateway | 512 MB |
  | postgres | 256 MB |
  | each mock | 192 MB |
  | redis | 128 MB: `maxmemory 96mb`, `noeviction`, so no limit or budget key is ever evicted |
  | caddy | 128 MB |

  Every long-running service has `restart: unless-stopped`.

## Known limitations and next steps

- **Sessions can't be revoked server-side before they expire.** They are signed cookies,
  with no session store. Deactivating the user does end them, since each request reloads
  the user. A server-side session table would allow "log out everywhere".
- **Changing a password doesn't end existing sessions.**
- **Deactivating a developer doesn't revoke their tenant's API keys.** Keys belong to the
  tenant, not the user.
- **Limits are per tenant only.** Per-key and per-user limits would be the next step.
- **`/admin/usage` scans the whole ledger** for its range. A daily rollup table would
  keep it fast as the ledger grows.
- **Gemini's error bodies aren't relayed.** Gemini returns errors as a JSON array, which
  the gateway doesn't pass on, so clients see a generic `upstream_error` with the status
  code.
- **The semantic cache is off by default.** B5 measured it adding 2.6 points of hit rate
  (64.2% vs 61.6%), but its miss path ran 91–103 ms at p99, against a 25 ms target.
- **The `/login` form has no CSRF token** (login CSRF). Every request after login does
  need one.
- **The ledger queue is in-process.** A graceful shutdown drains it, but a hard crash
  loses events still queued (up to 0.5 s or 200 events per replica). The Redis Streams
  pipeline of SPEC Phase 2.2 would make it durable.
