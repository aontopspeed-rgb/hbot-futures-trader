#!/usr/bin/env bash
set -euo pipefail

# Idempotent bootstrap script for Ubuntu/Debian GCP e2-micro (asia-southeast1)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "=== [1/4] Ensure 1 GB swapfile (prevents OOM on e2-micro 1 GB RAM) ==="
if ! swapon --show | grep -q '/swapfile'; then
  if [ ! -f /swapfile ]; then
    sudo fallocate -l 1G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=1024
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile
  fi
  sudo swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
  echo "Swapfile enabled."
else
  echo "Swapfile already active."
fi

echo "=== [2/4] Install Docker & Docker Compose v2 if missing ==="
if ! command -v docker >/dev/null 2>&1; then
  sudo cloud-init status --wait >/dev/null 2>&1 || true
  APT_LOCK=(-o DPkg::Lock::Timeout=300)
  sudo apt-get "${APT_LOCK[@]}" update -y
  sudo apt-get "${APT_LOCK[@]}" install -y ca-certificates curl gnupg docker.io
  if ! docker compose version >/dev/null 2>&1; then
    sudo apt-get "${APT_LOCK[@]}" install -y docker-compose-v2 || {
      sudo install -m 0755 -d /etc/apt/keyrings
      curl -fsSL https://download.docker.com/linux/$(. /etc/os-release && echo "$ID")/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
      sudo chmod a+r /etc/apt/keyrings/docker.gpg
      echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/$(. /etc/os-release && echo "$ID") $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
      sudo apt-get "${APT_LOCK[@]}" update -y
      sudo apt-get "${APT_LOCK[@]}" install -y docker-compose-plugin
    }
  fi
  sudo systemctl enable --now docker
  sudo usermod -aG docker "$USER" || true
  echo "Docker installed."
else
  echo "Docker already installed: $(docker --version)"
fi

echo "=== [3/4] Verify bot/.env exists (never stored in Git) ==="
if [ ! -f "${BOT_DIR}/.env" ]; then
  echo "ERROR: ${BOT_DIR}/.env is missing."
  echo "Copy it securely from your Mac first, e.g.:"
  echo "  scp \"/Users/tanapol/Desktop/เทรดหุ้น/bot/.env\" <user>@<vm-ip>:${BOT_DIR}/.env"
  exit 1
fi

echo "=== [4/4] Build & start hbot container ==="
cd "${BOT_DIR}"
sudo docker compose up -d --build
echo "--- Running check_setup.py inside container ---"
sudo docker compose exec -T hbot python scripts/check_setup.py
echo "--- Recent container logs ---"
sudo docker compose logs --tail=25 hbot
