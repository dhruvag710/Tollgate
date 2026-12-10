# Tollgate

Tollgate is a self-hosted, OpenAI-compatible LLM gateway. Point any OpenAI SDK at it by
changing only `base_url`, and one set of provider keys can be shared safely across many
tenants. Each tenant gets its own API keys, rate limits, monthly budget, allowed models
and a metered usage ledger. Admins and developers manage it from a built-in web dashboard.

**Features**

- **OpenAI-compatible:** `/v1/chat/completions` (streamed or not) and `/v1/models`. Any
  OpenAI SDK works unchanged.
- **Multi-tenant API keys:** shown once, stored only as HMAC-SHA256 hashes, revocable
  instantly on every replica.
- **Rate limits:** requests and tokens per minute, per tenant. They are enforced
  atomically in Redis, so they hold exactly across any number of replicas.
- **Budgets:** monthly spend limits in USD, with a bounded overshoot.
- **Usage metering:** one ledger row per request, costed at the configured list price.
  Reports by day, model and key.
- **Provider failover:** routes are tried in priority order, with circuit breakers shared
  by every replica. A request is never retried once bytes have streamed.
- **Exact-match response cache**, plus an optional semantic cache.
- **RBAC dashboard:** admins manage tenants, keys, users and see provider health.
  Developers self-serve their own keys and usage. Sessions, CSRF tokens and a login
  rate limit protect it.
- **HTTPS deployment on one server** with Caddy and Let's Encrypt, no domain needed.
- **Observability and testing:** Prometheus metrics, JSON logs, benchmarks, concurrency
  and chaos tests.

| Document | What's in it |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Design: components, request lifecycle, concurrency, RBAC, security, limitations |
| [DEPLOY.md](DEPLOY.md) | Step-by-step deployment on an AWS EC2 instance with HTTPS |
| [SPEC.md](SPEC.md) | The full specification and milestones |
| [BENCHMARKS.md](BENCHMARKS.md) | Measured overhead, throughput, failover and cache results |

**Status:** v1 (phases 1.1–1.7) is complete. v2 adds failover with shared circuit
breakers (2.1), the exact-match cache (2.3) and the semantic cache (2.4), which is off by
default. On top of those are the RBAC dashboard and the single-server HTTPS deployment.

## Quickstart (local)

Needs Docker. The first `--build` downloads base images and installs dependencies, so it
takes longest; with the images built, these steps took 20 s from `up` to the response.

```sh
docker compose up --build -d
# Create a tenant and its first API key. The key is printed once; only its hash is stored.
docker compose exec gateway python scripts/create_tenant.py --name demo
export TOLLGATE_KEY=tg_live_...   # the api_key printed above
curl -s localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $TOLLGATE_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}'
```

On Windows (PowerShell):

```powershell
docker compose up --build -d
# Create a tenant and its first API key. The key is printed once; only its hash is stored.
docker compose exec gateway python scripts/create_tenant.py --name demo
$env:TOLLGATE_KEY = "tg_live_..."   # the api_key printed above
pip install openai
python -c "import os; from openai import OpenAI; c=OpenAI(base_url='http://localhost:8000/v1', api_key=os.environ['TOLLGATE_KEY']); print(c.chat.completions.create(model='gpt-4o-mini', messages=[{'role':'user','content':'hi'}]).choices[0].message.content)"
```

### Open the dashboard

Create the first admin; the script asks for a password (at least 8 characters):

```sh
docker compose exec gateway python scripts/create_user.py --email you@example.com --role admin
```

Open [localhost:8000](http://localhost:8000/) and log in. Under **Tenants**, an admin
creates tenants, sets their limits, budget and models, issues API keys and adds
developer logins. A developer who logs in sees their own tenant's usage, spend and
budget, and creates or revokes their own keys.

The default stack routes every model to the mock providers (`gpt-4o-mini` fails over from
`mock_provider` to `mock_provider_secondary`), so no provider keys are needed,
and runs with `DEV_MODE=true` and development-only `KEY_PEPPER`, `ADMIN_TOKEN` and
`SESSION_SECRET` values (the gateway warns about this at startup). Without `DEV_MODE` it refuses to start
with those values. Anywhere but your own machine, copy `.env.example` to `.env`, set real
secrets there and `DEV_MODE=false`.

**`KEY_PEPPER` is part of every stored key hash: changing it invalidates every API key
ever issued.** Choose it once and keep it secret; rotating it means reissuing all keys.

## Deploy to a server

1. Launch an Ubuntu 24.04 server (2 GB+), with ports 80 and 443 open, and install Docker.
2. `git clone` the repo, then run `bash scripts/gen_env.sh`. It asks for a domain, which
   can be `<public-ip-with-dashes>.sslip.io`, and a provider key, and generates every
   secret.
3. `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build`. Only
   Caddy is exposed, on 80/443, with an automatic HTTPS certificate.
4. `docker compose exec gateway python scripts/seed_demo.py` creates a demo admin,
   tenants, logins and keys.
5. Open `https://<domain>`. [DEPLOY.md](DEPLOY.md) has every step, the failover demo
   and troubleshooting.

## Use it

Give a client a tenant's API key and the gateway's URL; nothing else changes:

```python
from openai import OpenAI

client = OpenAI(base_url="https://<domain>/v1", api_key="tg_live_...")
reply = client.chat.completions.create(
    model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}]
)
print(reply.choices[0].message.content)

for chunk in client.chat.completions.create(
    model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}], stream=True
):
    print(chunk.choices[0].delta.content or "", end="")
```

Use a model your providers file defines (`GET /v1/models` lists them; locally
`base_url="http://localhost:8000/v1"`). Responses carry `X-Tollgate-Provider`,
`X-Tollgate-Cache` and `X-RateLimit-*` headers. Errors use OpenAI's JSON shape, so SDKs
handle them: for example 429 `rpm_exceeded`, 402 `budget_exceeded`, 401
`invalid_api_key`.

## How it works

[ARCHITECTURE.md](ARCHITECTURE.md) has the diagrams, the request lifecycle, the
concurrency guarantees and the known limitations. The details of each part:

### Streaming

Streaming is a true passthrough: each SSE event is forwarded as it arrives. Tollgate
always asks the provider for the final usage chunk, but only forwards it if the client
asked for it too. If the client disconnects, the upstream request is cancelled and the
partial usage is recorded, estimated with tiktoken. An upstream failure after the first
event ends the stream with an OpenAI-style error event; a failure before it is a normal
HTTP error.

### Failover and circuit breakers

A model lists its providers in priority order (`routes` in the providers file). A
request that fails at one before any byte of the response has arrived moves on to the
next: a connection error, a timeout before the first byte (`first_byte_timeout_s`, by
default the read timeout), a 5xx, a 429, or a 401/403 (the provider refusing Tollgate's
own key). Other 4xx are relayed, and nothing is retried after the provider's first byte.
Breaker settings (`window_s`, `min_requests`, `failure_ratio`, `cooldown_s`; defaults
10 s, 20, 50%, 30 s) can be changed in the providers file, and per provider. If every
route is open the request gets a 503 with `Retry-After`. `GET /admin/providers` shows
each breaker's state.

No request ever waits on a name lookup. Each provider's hostname is looked up in the
background every 5 s (`PROVIDER_DNS_REFRESH_S`), and new connections use the cached
addresses. If a name stops resolving, attempts at that provider fail at once, count against
its breaker, and move on to the next provider. If the resolver stops answering, the cached
addresses stay in use. Connecting times out after 1.1 s (`connect_timeout_s` in the
providers file).

### Exact-match cache

A request whose answer shouldn't vary can be answered from Redis: temperature at most
0.3 (`CACHE_MAX_TEMPERATURE`; a request without one runs at the provider's default, 1, so
is never cached), one choice, no tools, the tenant's `cache_enabled` set, and no
`X-Tollgate-Cache: bypass` header. The key is every parameter that can change the answer:
change any of them, even one Tollgate doesn't know, and it misses. Each tenant's entries are
its own. Only complete answers are kept, for 24 h by default (`EXACT_CACHE_TTL_S`), and a
plain answer serves streamed requests too, replayed as SSE, and the other way round.

A hit is admitted like any request, budget and rate limits included, but costs nothing
beyond its RPM slot: its token reservation is refunded, nothing is billed, and its usage
event records `cache_status = HIT` and what the answer would have cost (`saved_cost_usd`).
Responses say `X-Tollgate-Cache: HIT`, `MISS` or `BYPASS`. The cache adds no Redis call:
the admission call reads the entry, and the settle call stores one.

### Semantic cache

Off by default. With it on, a cacheable request that misses the exact layer can be
answered by meaning, in two stages:

1. Its last user message is embedded (`all-MiniLM-L6-v2`). The nearest cached question of
   the same tenant and scope (same model, system prompt, earlier turns and parameters) is a
   candidate if their similarity is at least 0.68.
2. An NLI cross-encoder (`nli-deberta-v3-xsmall`) reads both questions. It is a hit only if
   each question entails the other, with a probability of at least 0.90.

[B4](BENCHMARKS.md#b4-semantic-cache-evaluation) chose both models and thresholds: an
embedding model alone can't tell "JSON to YAML" from "YAML to JSON".

```sh
docker compose -f docker-compose.yml -f docker-compose.semantic.yml up -d --build
```

turns it on. The command:

- builds the gateway image with PyTorch (CPU) and both models in it, at the revisions B4
  measured;
- sets the six `SEMANTIC_CACHE_*` settings B4 chose (`.env.example`);
- raises each replica's memory limit to 2 GiB, since both models load into every gateway
  process. [B5](BENCHMARKS.md#b5-cache-impact) measured a 1,420 MiB peak, against about
  200 MiB without the layer.

Each model runs in a bounded thread pool of its own, off the event loop. A request that
finds a pool full, or whose model fails or takes too long, is a miss and stores nothing in
the semantic layer. A request never fails because of the cache.

**It is off by default because B5 found it over budget.** On B5's workload it adds 2.6
points of hit rate over the exact layer, 64.2% against 61.6%. The cost:
- **Miss path over target:** 91 to 103 ms at p99, against a 25 ms target.
- **Rejected candidates:** a quarter of semantic lookups pay for a rejected check, about
  140 ms at the median.
- **Other requests slowed:** the models throttle a 1-CPU replica, which slows requests the
  cache can't serve.

See [B5](BENCHMARKS.md#b5-cache-impact).

### Usage

Every request that reaches a provider produces exactly one usage event, whatever happens:
`success`, `provider_error`, `client_disconnect`, `gateway_shutdown` (cut off by a shutdown)
or `gateway_error` (an internal error), with whatever usage is known. After a failover the
one event covers every attempt (`attempts`), adding an estimate for a provider that was
sent the prompt and never answered, since it may bill it. See SPEC.md §4.
Internal errors return an OpenAI-shaped 500 that carries only the request ID; a request
cut off by a shutdown gets a 503 with `Retry-After`, which OpenAI SDKs retry.

### Rate limits and budgets

Each tenant has a requests-per-minute and a tokens-per-minute limit, both token buckets
in Redis that refill continuously. A chat request reserves its estimated prompt tokens
plus its completion cap (`max_completion_tokens`, else `max_tokens`, else
`TPM_DEFAULT_MAX_TOKENS`, 1024 by default). Once its usage is known, the difference is
refunded or charged. Responses carry `X-RateLimit-Limit-Requests`,
`X-RateLimit-Remaining-Requests` and `X-RateLimit-Remaining-Tokens`. A request over a
limit gets an OpenAI-shaped 429 (`rpm_exceeded` or `tpm_exceeded`) with `Retry-After`
taken from the bucket. A request whose reservation exceeds the whole TPM limit gets
`request_too_large`, without `Retry-After`. If Redis is down, requests are refused with
503 rather than let through. Each gateway opens its Redis connections at startup
(`REDIS_MIN_CONNECTIONS`, the whole pool by default), so a freshly started gateway can
take a burst; it still starts if Redis is down.

Every request's usage, with its cost from the prices in the providers config, is a row
in the `usage_events` table, written in batches every 500 ms or 200 events; shutdown
writes whatever is still queued. A tenant with a `monthly_budget_usd` is admitted while
its month-to-date spend (UTC) is below it, and refused with an OpenAI-shaped 402
(`budget_exceeded`) once it isn't. Requests already in flight when the budget is crossed
still finish, so spend can overshoot by their cost. Raising the budget takes effect at
once.

Tenants and keys can also be managed over the admin API (`Authorization: Bearer
$ADMIN_TOKEN`): `POST /admin/tenants`, `PATCH /admin/tenants/{id}`,
`POST /admin/tenants/{id}/keys` and `DELETE /admin/keys/{id}`. A revoked key stops
working on every replica at once.

## Users and roles

People log in to the dashboard with an email and password, as an `admin` (the whole
gateway) or a `developer` (one tenant). Only the password's argon2 hash is stored.
Create users with the script (it asks for the password). An admin can also add a
developer from a tenant's page, and deactivate users or reset passwords on the Users page:

```sh
docker compose exec gateway python scripts/create_user.py --email you@example.com --role admin
# A developer belongs to one tenant:
docker compose exec gateway python scripts/create_user.py --email dev@example.com \
  --role developer --tenant-id <tenant_id>
```

`POST /auth/login` with `{"email": ..., "password": ...}` sets a session cookie
(`tollgate_session`: signed with `SESSION_SECRET`, HttpOnly, SameSite=Lax, Secure unless
`DEV_MODE`, valid for 8 hours from the last request). `GET /auth/me` returns the user and
`POST /auth/logout` ends the session. A wrong email, a wrong password and a deactivated
user all get the same 401 (`invalid_credentials`). A logged-in admin can use `/admin/*`
with the cookie alone, instead of the `ADMIN_TOKEN` bearer token, which still works; a
developer gets 403 (`forbidden`). Without `SESSION_SECRET`, login is disabled.

A request that changes anything and is authenticated by the session cookie must send the
session's CSRF token in an `X-CSRF-Token` header (the login response and `GET /auth/me`
return it in that header), or get 403 (`csrf_failed`). Bearer tokens need none. Failed
logins are limited to 5 per client address and email and 30 per address, per 5 minutes
(429 `too_many_login_attempts`); behind a proxy that sets `X-Forwarded-For` itself, set
`TRUST_PROXY_HEADERS=true`.

```sh
curl -c jar -H 'Content-Type: application/json' localhost:8000/auth/login \
  -d '{"email": "you@example.com", "password": "..."}'
curl -b jar localhost:8000/auth/me
```

The dashboard's JSON APIs. "admin" means a logged-in admin or the `ADMIN_TOKEN`;
"developer" means a logged-in developer, and only for their own tenant.

| Method | Path | Role |
|---|---|---|
| GET | `/admin/tenants`, `/admin/tenants/{id}` (spend this month, keys, developers) | admin |
| GET | `/admin/tenants/{id}/keys?include_revoked=` | admin |
| GET | `/admin/tenants/{id}/usage?from=&to=&group_by=day\|model\|key` | admin |
| GET | `/admin/usage?from=&to=&group_by=day\|tenant\|model` | admin |
| POST, GET | `/admin/users` (`?tenant_id=`) | admin |
| PATCH | `/admin/users/{id}` (`is_active`, `password`) | admin |
| GET | `/me/tenant`, `/me/keys`, `/me/usage?from=&to=&group_by=day\|model\|key` | developer |
| POST, DELETE | `/me/keys`, `/me/keys/{id}` (at most 10 active keys) | developer |

Usage ranges are UTC, `from` inclusive and `to` exclusive, by default the last 30 days,
at most 92. Reports and month-to-date spend come from the ledger, so they can trail
requests by up to `LEDGER_FLUSH_INTERVAL_S`.

## Observability

Each gateway process serves Prometheus metrics at `/metrics`:

| Metric | Type | What |
|---|---|---|
| `tollgate_requests_total{status,model,provider,cache}` | counter | chat requests, by outcome: the usage status (`success`, `provider_error`, `client_disconnect`, `rate_limited`, `budget_exceeded`, ...) or, for requests turned away before that, the error code (`auth_unavailable`, `invalid_api_key`, ...) |
| `tollgate_request_duration_seconds` | histogram | arrival to the end of the response or stream |
| `tollgate_gateway_overhead_seconds` | histogram | time a request that reached a provider spent in the gateway, not waiting on the provider, until its response started |
| `tollgate_ttft_seconds` | histogram | streamed requests: arrival to first token |
| `tollgate_ratelimit_rejections_total{limit}` | counter | `rpm`, `tpm`, `request_too_large` |
| `tollgate_ledger_queue_depth` | gauge | usage events not yet written to Postgres |

Label values come from fixed sets (configured models and providers, known statuses);
anything else is `other`, so clients can't create new series. Metrics are per process:
scrape every replica directly (nginx refuses `/metrics`), and run one uvicorn worker per
replica (`WEB_CONCURRENCY=1`), scaling with replicas.

Logs are one JSON object per line on stderr (`ts`, `level`, `logger`, `message`,
`request_id`), uvicorn's included, every line logged during a request carrying its
`X-Request-ID`. `LOG_LEVEL` sets the level for all of them. Prompts and keys are never
logged, and the access log drops query strings.

To run three gateway replicas behind nginx, sharing Postgres and Redis:
`docker compose -f docker-compose.yml -f docker-compose.scale.yml up -d`.

## Performance

Measured against the mock provider on a 4-core laptop (Intel i7-1165G7), each gateway
replica limited to one CPU; medians of 3 runs. [BENCHMARKS.md](BENCHMARKS.md) has the
environment, method, ranges across runs and the raw k6 output.

| | Result |
|---|---|
| Gateway overhead at 100 RPS, non-streamed | 2.61 ms p50, 13.03 ms p99 |
| Added time to first chunk at 100 RPS, streamed | 1.13 ms p50, 10.56 ms p99 |
| Max sustained throughput (p99 overhead ≤ 50 ms) | 250 RPS with 1 replica, 275 RPS with 3 |

At 100 RPS both p99s are within SPEC's 20 ms target. BENCHMARKS.md also has:
- **B3**, failover with the primary killed: no request failed in 5 runs at 200 RPS and 1 at
  300. Until the primary's breaker opens, about 6 s after the kill, each request waits out the
  1.1 s connect timeout, then succeeds on the secondary.
- **B5**, the cache's impact: the semantic layer adds 2.6 points of hit rate on B5's workload,
  but its miss path is over its 25 ms budget, so it stays off by default. One replica can't sustain SPEC's
500 RPS on this machine, and 3 replicas barely outscale one here. BENCHMARKS.md has the
details, including how a cheaper healthcheck took the p99s down from 43 ms and 142 ms.

## Mock provider

`mock_provider/` is a fake OpenAI-compatible server used by all tests and benchmarks.
Behaviour is set by env var at startup or per request with headers (`X-Mock-Latency-Ms`,
`X-Mock-TTFT-Ms`, `X-Mock-Tokens-Per-Sec`, `X-Mock-Fail-Rate`, `X-Mock-Fail-Mode`,
`X-Mock-Output-Tokens`, `X-Mock-Seed`). The same seed always produces the same output.
`PUT /mock/behaviour` changes its defaults while it runs, which is how the chaos tests
take one provider down and bring it back. `GET /mock/stats` reports the tokens it served.
See the docstring in [mock_provider/app.py](mock_provider/app.py) for details.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
pytest --cov                  # everything, including perf checks
pytest -m "not perf" --cov    # what CI runs: perf checks depend on the machine
ruff check . && ruff format --check . && mypy
```

Integration tests start throwaway Postgres and Redis containers, so they need Docker.

The chaos tests (SPEC §8: X1–X4) run against the compose stack, and only when asked for:
`docker compose up -d --build`, then `pytest tests/chaos`. They take a mock provider down
and restart Redis, so nothing else should be using the stack; X2 waits out a 30 s
breaker cooldown.

`bash bench/run_all.sh` runs the benchmarks (about an hour) in a separate compose project
with fixed CPU and memory limits, and writes the raw k6 output to `bench/results/`;
`python bench/report.py bench/results/<timestamp>` turns it into BENCHMARKS.md's tables.
`bash bench/run_v2.sh` runs B5 and B3 the same way (about 75 minutes), and
`python bench/v2_report.py bench/results/v2-<timestamp>` makes their tables. B5 first needs
its workload's text, downloaded and checked against committed checksums:
`python bench/workloads/make_workload.py --text`.

With `SERVER_TIMING=true`, responses carry a `Server-Timing` header breaking down the
gateway's time per stage (`auth`, `body`, `upstream-*`, plus `other`, `gateway` and
`total`); the perf test prints it.
