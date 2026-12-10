# Deploying Tollgate on one AWS EC2 instance

The whole stack on one Ubuntu 24.04 server with Docker: Caddy in front with
HTTPS, the gateway, Postgres, Redis and the two mock providers. Real traffic
goes to Google Gemini through its OpenAI-compatible endpoint.

| File | What it is |
|---|---|
| `docker-compose.prod.yml` | Production override: only Caddy publishes ports (80, 443); secrets from `.env`; `DEV_MODE=false`; memory limits for a 2 GB box |
| `deploy/Caddyfile` | HTTPS for `$DOMAIN`, unbuffered streaming, `/metrics` hidden |
| `config/providers.demo.yaml` | Gemini plus the mocks, and the models below |
| `scripts/gen_env.sh` | Writes `.env` with random secrets |
| `scripts/seed_demo.py` | Demo admin, tenants, developer logins and API keys |
| `scripts/demo_failover.py` | Takes the primary mock down and back up, and shows the circuit breakers |

The demo's models (`config/providers.demo.yaml`):

| Model | Routes | Price per 1M tokens (in / out) |
|---|---|---|
| `gemini-3.8-flash` | Gemini | $0.75 / $3.75 |
| `gemini-3.6-flash` | mock, then Gemini: the failover demo | $0.75 / $3.75 |
| `mock-fast` | mock, then mock-secondary: free load tests | $0.01 / $0.02 |

Tollgate sends the model name to the provider unchanged, so the models that
reach Gemini carry Gemini model IDs. The prices are Google's paid list prices
through 2026-12-31; they double on 2027-01-01, so update the file then. Google
bills its free tier $0, but Tollgate still meters every request at list price.

## 1. Launch the instance

In the EC2 console, **Launch instance**:

- **AMI:** Ubuntu Server 24.04 LTS (x86_64).
- **Type:** `t3.small` (2 GB) is enough; `t3.medium` (4 GB) gives headroom.
- **Key pair:** create or pick one, and keep the `.pem` file.
- **Storage:** 20 GB gp3.
- **Security group**, inbound rules:

  | Type | Port | Source |
  |---|---|---|
  | SSH | 22 | **My IP** only |
  | HTTP | 80 | Anywhere (0.0.0.0/0 and ::/0) |
  | HTTPS | 443 | Anywhere (0.0.0.0/0 and ::/0) |

  Port 80 must stay open even though everything is served over HTTPS. Let's
  Encrypt checks it before it issues the certificate, and Caddy uses it to
  redirect to HTTPS.

**Elastic IP (recommended).** Go to EC2 → Elastic IPs → **Allocate**, then
**Associate** it with the instance. Without one, the public IP changes on every
stop/start, and with it the domain name and the certificate.

Your domain is the public IP with dashes, under `sslip.io`, which resolves to
that IP for free. For example, IP `3.110.20.5` gives the domain
**`3-110-20-5.sslip.io`**. Check it from your laptop:

```bash
nslookup 3-110-20-5.sslip.io     # should answer 3.110.20.5
```

## 2. Prepare the server

```bash
chmod 400 ~/Downloads/tollgate.pem
ssh -i ~/Downloads/tollgate.pem ubuntu@3.110.20.5
```

On the server, add 2 GB of swap if it has less than 4 GB of RAM:

```bash
free -h
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h                          # Swap: 2.0Gi
```

Install Docker Engine and the compose plugin with Docker's convenience script.
Then let the `ubuntu` user run Docker without `sudo`:

```bash
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh
sudo usermod -aG docker ubuntu
exit                             # log out and back in for the group to apply
```

```bash
ssh -i ~/Downloads/tollgate.pem ubuntu@3.110.20.5
docker compose version           # Docker Compose version v2.x or later
```

## 3. Deploy

```bash
git clone -b rbac-dashboard https://github.com/dhruvag710/Tollgate.git tollgate
cd tollgate
bash scripts/gen_env.sh
```

`gen_env.sh` asks for:

- `DOMAIN`, for example `3-110-20-5.sslip.io`;
- your Gemini API key (it is not echoed).

It writes `.env` (mode 600) with random `POSTGRES_PASSWORD`, `KEY_PEPPER`,
`ADMIN_TOKEN` and `SESSION_SECRET`. If `.env` already exists, it refuses to
run. `.env` also sets `COMPOSE_FILE`, so on this server a plain `docker compose
...` uses both files. The long `-f` form below always works too.

Start everything:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

The first build takes a few minutes. Then check:

```bash
docker compose ps -a              # everything Up (healthy); migrate Exited (0)
docker compose logs migrate       # ... Running upgrade 0003 -> 0004, Users of the dashboard
docker compose logs caddy | grep -i certificate   # "certificate obtained successfully"
```

Seed the demo accounts:

```bash
docker compose exec gateway python scripts/seed_demo.py
```

It creates:

- admin `admin@tollgate.demo`;
- tenants with a developer login each:

  | Tenant | Login | Limits | Models |
  |---|---|---|---|
  | `rahul` | `rahul@tollgate.demo` | 20 rpm, 20k tpm, $0.05/month | `gemini-3.8-flash`, `gemini-3.6-flash` |
  | `priya` | `priya@tollgate.demo` | 60 rpm, $1/month | all |
  | `aman` | `aman@tollgate.demo` | 5 rpm, no budget | `mock-fast`, `gemini-3.6-flash` |

It prints each new password and one API key per tenant **once**, so copy them
now. To choose the passwords yourself, pass `--admin-password ...` and
`--developer-password ...`. Running it again creates nothing twice and changes
no password.

Open **https://3-110-20-5.sslip.io** and log in as `admin@tollgate.demo`.

## 4. Try it

From your laptop, with a tenant's API key (`-i` shows the
`X-Tollgate-Provider` header):

```bash
DOMAIN=3-110-20-5.sslip.io
KEY=tg_live_...                  # rahul's key from seed_demo.py

curl -i https://$DOMAIN/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "Say hello in five words."}]}'

# Streamed: chunks arrive as Gemini sends them.
curl -N https://$DOMAIN/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "gemini-3.8-flash", "stream": true, "stream_options": {"include_usage": true}, "messages": [{"role": "user", "content": "Count to ten."}]}'
```

Any OpenAI SDK works with `base_url="https://3-110-20-5.sslip.io/v1"` and the
Tollgate key as `api_key`.

### The failover demo

Run these on the server. The mocks have no host port, so the script runs inside
the gateway container:

```bash
docker compose exec gateway python scripts/demo_failover.py status   # breakers, mock UP
docker compose exec gateway python scripts/demo_failover.py down     # mock fails every request
```

Now send `gemini-3.6-flash` (rahul's or aman's key). With the mock up,
`X-Tollgate-Provider: mock` answers; with it down, the same request comes back
`X-Tollgate-Provider: gemini`. After 3 failed attempts in 30 s, `status` shows
the mock's breaker `open`, and requests skip it entirely.

```bash
docker compose exec gateway python scripts/demo_failover.py up       # mock answers again
docker compose exec gateway python scripts/demo_failover.py status   # closes after a probe, 15 s on
```

## 5. Troubleshooting

| Symptom | Check |
|---|---|
| Anything | `docker compose ps -a`, then `docker compose logs --tail 100 <service>` (`gateway`, `caddy`, `postgres`, `redis`, `migrate`) |
| Browser says the certificate is invalid, or the site doesn't load | `docker compose logs caddy`. Ports 80 and 443 must be open to **Anywhere** in the security group. `DOMAIN` in `.env` must be the **current** public IP with dashes (`curl -s https://checkip.amazonaws.com` on the server). If the IP changed: fix `DOMAIN` in `.env`, then `docker compose up -d caddy` |
| `too many certificates` / rate limited in Caddy's log | Let's Encrypt limits repeated issuance for one name. Caddy keeps the certificate in the `caddy_data` volume, so don't delete volumes (`down -v`) between tries. Wait, or use another IP |
| `502` from Caddy | The gateway isn't up: `docker compose ps gateway`, `docker compose logs gateway` |
| `Upstream provider 'gemini' returned HTTP 400` | Usually the API key: Gemini answers a bad key with 400. Test it directly; this prints only the status, 200 for a good key: `docker compose exec gateway python -c "import os,httpx; print(httpx.get('https://generativelanguage.googleapis.com/v1beta/openai/models', headers={'Authorization': 'Bearer ' + os.environ['GEMINI_API_KEY']}).status_code)"`. Fix `GEMINI_API_KEY` in `.env`, then `docker compose up -d gateway` |
| Gemini requests fail with 429 although the tenant is under its limits | Google's free tier has its own per-minute limit; wait a minute |
| Slow, or containers restarting | `free -h` (swap on?), `docker stats --no-stream`; `docker compose ps` shows restarts |
| `docker compose` complains a variable is unset | `.env` is missing or incomplete: it must be in the repo directory |

Restarting:

```bash
docker compose restart gateway        # one service
docker compose up -d                  # bring everything back to the compose files
docker compose down && docker compose up -d   # full restart, data kept
```

Updating to the latest code on the branch:

```bash
git pull
docker compose up -d --build          # migrations run again automatically
```

The containers restart on their own after a crash or a reboot
(`restart: unless-stopped`).

## 6. Security, and after the demo

- `.env` holds your Gemini key and every secret. Never commit it: `.gitignore`
  excludes it, so don't force-add it. Don't print it while sharing your screen.
  If the key leaks, revoke it in Google AI Studio and create a new one.
- `ADMIN_TOKEN` (in `.env`) is a bearer token for the whole `/admin` API.
- **Stop the instance after the demo** (EC2 → Instance state → Stop), and
  terminate it when you no longer need it. AWS keeps billing an Elastic IP
  while the instance is stopped, so release the Elastic IP when you're done.
