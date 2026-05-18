# Установка за 5 минут

## Вариант 1. Docker (любой сервер с Docker)

```bash
tar xzf vpn-service.tar.gz
cd vpn-service
cp .env.example .env
nano .env          # вписать TELEGRAM_TOKEN, ADMIN_PASSWORD, PUBLIC_BASE_URL, TELEGRAM_ADMINS
docker compose up -d --build
docker compose logs -f
```

Готово. Открыть `http://<ip>:8080/` (логин/пароль из `.env`).

## Вариант 2. Без Docker (Ubuntu 22.04+/Debian 12+)

```bash
sudo apt update && sudo apt install -y python3 python3-venv curl unzip
tar xzf vpn-service.tar.gz
cd vpn-service
./scripts/install.sh
nano .env

# Однократный запуск, чтобы убедиться что всё работает:
.venv/bin/python -m api.main &      # админка
.venv/bin/python -m checker.main --once   # одна проверка
.venv/bin/python -m bot.main &      # бот
```

Для production — systemd:

```bash
sudo useradd -r -s /usr/sbin/nologin -d /opt/vpn-service vpn || true
sudo rsync -a --delete ./ /opt/vpn-service/
sudo chown -R vpn:vpn /opt/vpn-service
sudo cp scripts/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vpn-api vpn-checker vpn-bot
```

## Дальше

1. Зайти в админку, поменять пароль (значения `.env` → `docker compose restart`).
2. Открыть Telegram → найти своего бота → `/start` → получить ссылку-подписку.
3. Открыть Happ / v2rayNG / NekoBox → «Добавить из URL» → вставить ссылку.

Подробнее — в `README.md`.
