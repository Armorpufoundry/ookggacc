#!/usr/bin/env bash
# Install dependencies + Xray-core for native (non-Docker) deployment.
set -euo pipefail

cd "$(dirname "$0")/.."

echo "==> Creating virtualenv (.venv)"
python3 -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate

echo "==> Installing python dependencies"
pip install --upgrade pip
pip install -r requirements.txt

echo "==> Downloading xray-core"
mkdir -p xray-bin && cd xray-bin
ARCH=$(uname -m)
case "$ARCH" in
    x86_64|amd64) ZIP="Xray-linux-64.zip" ;;
    aarch64|arm64) ZIP="Xray-linux-arm64-v8a.zip" ;;
    armv7l) ZIP="Xray-linux-arm32-v7a.zip" ;;
    *) echo "Unknown arch $ARCH"; exit 1 ;;
esac
curl -fsSL "https://github.com/XTLS/Xray-core/releases/latest/download/${ZIP}" -o xray.zip
unzip -o xray.zip xray geoip.dat geosite.dat
chmod +x xray
rm xray.zip
cd ..

if [[ ! -f .env ]]; then
    echo "==> Creating .env from .env.example"
    cp .env.example .env
    echo "    !!! Don't forget to edit .env (TELEGRAM_TOKEN, ADMIN_PASSWORD, PUBLIC_BASE_URL)"
fi

echo "==> Done. To start:"
echo "    source .venv/bin/activate"
echo "    python -m api.main      # admin + subscription API on :8080"
echo "    python -m checker.main  # background checker (every 5 min)"
echo "    python -m bot.main      # telegram bot"
