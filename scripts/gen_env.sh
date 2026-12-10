#!/usr/bin/env bash
# Writes the production .env for docker-compose.prod.yml (DEPLOY.md): random
# secrets, plus the DOMAIN and Gemini API key you type in. Never overwrites an
# existing .env. The file is readable by its owner only.
#
#   bash scripts/gen_env.sh
set -euo pipefail

cd "$(dirname "$0")/.."
ENV_FILE=.env

if [[ -e $ENV_FILE ]]; then
  echo "error: $ENV_FILE already exists; move it away first if you mean to replace it" >&2
  exit 1
fi
command -v openssl >/dev/null || { echo "error: openssl is not installed" >&2; exit 1; }

read -rp "DOMAIN (e.g. 3-110-20-5.sslip.io, or localhost): " domain
domain=${domain// /}
[[ -n $domain ]] || { echo "error: DOMAIN is required" >&2; exit 1; }

read -rsp "Gemini API key (not echoed): " gemini_key
echo
[[ -n $gemini_key ]] || { echo "error: the Gemini API key is required" >&2; exit 1; }

umask 077  # created as 600, never readable by others, not even for a moment
cat > "$ENV_FILE" <<ENV
# Production settings for docker-compose.prod.yml, written by scripts/gen_env.sh.
# Never commit this file (.gitignore excludes it).

# Lets plain \`docker compose ...\` on this server use the production stack.
COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml

DOMAIN=$domain
GEMINI_API_KEY=$gemini_key

POSTGRES_PASSWORD=$(openssl rand -hex 24)
# Changing KEY_PEPPER invalidates every issued API key.
KEY_PEPPER=$(openssl rand -hex 32)
ADMIN_TOKEN=$(openssl rand -hex 32)
# Changing SESSION_SECRET logs every user out.
SESSION_SECRET=$(openssl rand -hex 32)
DEV_MODE=false
ENV
chmod 600 "$ENV_FILE"

echo "Wrote $ENV_FILE (mode 600). The admin token for the API is ADMIN_TOKEN in it."
