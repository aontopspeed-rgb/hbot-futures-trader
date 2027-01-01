#!/usr/bin/env bash
set -euo pipefail

# Pull-based auto-deploy for GCP Singapore VM (runs safely via cron every 5 min).
# Preserves untracked bot/.env, bot/data/, and bot/reports/.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
LOCK_FILE="/tmp/hbot_auto_update.lock"

exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  exit 0
fi

cd "${REPO_DIR}"
git fetch origin main --quiet

LOCAL="$(git rev-parse HEAD)"
REMOTE="$(git rev-parse origin/main)"

if [ "${LOCAL}" = "${REMOTE}" ]; then
  exit 0
fi

CHANGED="$(git diff --name-only "${LOCAL}" "${REMOTE}")"
SUMMARY="$(git log -1 --pretty='%h %s' "${REMOTE}")"
echo "[$(date -u +%FT%TZ)] Updating ${LOCAL:0:7} -> ${REMOTE:0:7}: ${SUMMARY}"

git merge --ff-only origin/main

if echo "${CHANGED}" | grep -qE '^bot/(src/|scripts/|pyproject\.toml|Dockerfile|docker-compose\.yml)'; then
  echo "[$(date -u +%FT%TZ)] Bot code/config changed; rebuilding hyperliquid-hbot..."
  cd "${REPO_DIR}/bot"
  sudo docker compose up -d --build
  sudo docker compose exec -T hbot python scripts/check_setup.py
  sudo docker compose exec -T hbot python -c "
import html, sys
from hbot.config import Settings
from hbot.integrations.telegram_notify import TelegramNotifier
summary = html.escape(sys.argv[1])
TelegramNotifier(Settings()).send(
    f'🔄 <b>Auto-Deploy สำเร็จบน GCP Singapore!</b>\n'
    f'• Commit: <code>{summary}</code>\n'
    f'• บอทรีสตาร์ตและออนไลน์ปกติแล้วครับ'
)
" "${SUMMARY}"
else
  echo "[$(date -u +%FT%TZ)] Non-bot files updated; keeping running container untouched."
fi
