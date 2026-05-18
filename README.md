# VPN-сервис — подписка на VLESS + Telegram-бот + Веб-админка

Полностью самодостаточная связка из 3 сервисов:

| Сервис      | Что делает                                                                                     |
|-------------|------------------------------------------------------------------------------------------------|
| **checker** | Каждые **5 минут** скачивает свежий список VLESS-ссылок из `SOURCE_URL`, поднимает по очереди `xray` с каждой конфигурацией и через локальный SOCKS5 делает `GET https://www.gstatic.com/generate_204` — ровно как это делает Happ. Невалидные после 3 подряд сбоев удаляются. |
| **api**     | FastAPI: публичный `GET /sub/<token>` возвращает **base64**-encoded список валидных конфигов с заголовками `Subscription-Userinfo`, `Profile-Update-Interval` и `Profile-Title` — формат понимают Happ, v2rayN/NG, NekoBox, Hiddify, Streisand и др. На том же порту живёт защищённая Basic-Auth админка на Tailwind. |
| **bot**     | Telegram-бот на aiogram 3. Команды `/start`, `/sub`, `/status`, `/help`, инлайн-кнопки «Моя подписка / Инструкция / Перевыпустить токен», админские `/stats`, `/grant`, `/ban`, `/unban`. |

Все данные хранятся в SQLite (`./data/vpn.db`) — никаких внешних БД, можно поднять одной кнопкой.

---

## 📂 Структура

```
vpn-service/
├── shared/                   общий код
│   ├── config.py             загрузка .env
│   ├── vless.py              VLESS-парсер + генератор xray-конфигов
│   ├── xray_check.py         запуск xray + GET generate_204 через SOCKS5
│   └── db.py                 SQLite-слой (users / configs / check_log)
├── checker/main.py           бесконечный цикл проверки (5 мин)
├── api/
│   ├── main.py               FastAPI: /sub/{token} + /admin/*
│   ├── templates/            Jinja2 + TailwindCSS (CDN, без сборки)
│   └── static/
├── bot/main.py               aiogram 3 — Telegram-бот
├── xray-bin/                 xray + geoip.dat / geosite.dat (скачивается install.sh)
├── scripts/
│   ├── install.sh            нативная установка (venv + xray)
│   ├── seed.py               один раз заливает upstream в БД
│   └── systemd/              готовые unit-файлы
├── data/                     SQLite (создаётся автоматически)
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
├── .env.example
└── README.md  (этот файл)
```

---

## 🚀 Быстрый старт через Docker (рекомендуется)

> Нужно: `docker` ≥ 24 и `docker compose` v2.

```bash
# 1. Получили архив, распаковали:
tar xzf vpn-service.tar.gz
cd vpn-service

# 2. Создаём свой .env
cp .env.example .env
# Открываем .env и редактируем как минимум:
#   - TELEGRAM_TOKEN
#   - TELEGRAM_ADMINS  (свой Telegram ID через запятую)
#   - ADMIN_PASSWORD
#   - PUBLIC_BASE_URL  (https://my-vpn.example.com  — то, что увидит клиент)
nano .env

# 3. Собираем образ и запускаем все 3 сервиса
docker compose up -d --build

# 4. Логи
docker compose logs -f
```

Готово:

- админка: `http://<server>:8080/`  (логин/пароль из `.env`)
- подписка: `https://<your-domain>/sub/<TOKEN_ПОЛЬЗОВАТЕЛЯ>`  *(токен покажет бот)*
- Telegram-бот: пишем своему боту `/start`

> ⚠️ Для удобства поставьте перед API любой reverse-proxy (Caddy/Nginx) с TLS и
> укажите `PUBLIC_BASE_URL=https://...` — большинство клиентов **требуют HTTPS**
> для автообновления подписки.

### Пример Caddyfile

```caddy
my-vpn.example.com {
    encode gzip
    reverse_proxy 127.0.0.1:8080
}
```

---

## ⚙️ Нативная установка (без Docker)

Подойдёт для VPS с Debian/Ubuntu/CentOS.

```bash
sudo apt update && sudo apt install -y python3 python3-venv curl unzip
git clone <…> vpn-service && cd vpn-service   # или: tar xzf ... && cd vpn-service
./scripts/install.sh
nano .env                                      # см. .env.example

# опционально — заполняем БД сразу, не дожидаясь первой проверки
.venv/bin/python scripts/seed.py
```

Запуск всех трёх процессов через systemd:

```bash
sudo useradd -r -s /usr/sbin/nologin -d /opt/vpn-service vpn || true
sudo rsync -a --delete ./ /opt/vpn-service/
sudo chown -R vpn:vpn /opt/vpn-service
sudo cp scripts/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vpn-api vpn-checker vpn-bot
sudo journalctl -u vpn-api -f      # для отладки
```

Один раз вручную выполнить проверку всех серверов можно так:

```bash
.venv/bin/python -m checker.main --once
```

---

## 🛡️ Как работает проверка (happ-style)

Файл `shared/xray_check.py`:

1. Берёт `vless://...` URI и парсит его в структурированный объект.
2. Генерирует временный JSON-конфиг для `xray`:
   - один **socks-inbound** на `127.0.0.1:<свободный порт>` без авторизации,
   - один **vless-outbound** с правильными `streamSettings` (reality / tls /
     reality-pbk-sid / xhttp / ws / grpc / tcp+http header).
3. Запускает `xray run -c /tmp/xxx.json` как short-lived subprocess.
4. Ждёт пока поднимется SOCKS-слушатель (poll connect на порт).
5. Через `httpx.AsyncClient(proxy="socks5h://127.0.0.1:PORT")` делает
   `GET https://www.gstatic.com/generate_204` — это тот же URL и метод,
   что используют Android Connectivity Check, Happ, v2rayN, Streisand.
6. Если ответ `200/204` → конфиг **валиден**, latency сохраняется.
7. Если три проверки подряд провалились — конфиг помечается невалидным и
   полностью удаляется из БД (см. `MAX_FAILS_BEFORE_DROP`).
8. Каждая проверка логируется в таблицу `check_log` (видно на дашборде).

Параллелизм проверок управляется `CHECK_CONCURRENCY` (по умолчанию 16).

---

## 🤖 Telegram-бот

После задания `TELEGRAM_TOKEN` в `.env` бот сам поднимется в контейнере `bot`.

| Команда | Кому | Что делает |
|---|---|---|
| `/start` | всем | Регистрирует пользователя, выдаёт меню с подпиской |
| `/sub` | всем | Печатает ссылку-подписку + one-tap кнопки клиентов |
| `/status` | всем | Текущий срок действия + сколько серверов в системе |
| `/help` | всем | Инструкция + ссылки на клиенты |
| `/stats` | админ | Общее число пользователей / серверов / последняя проверка |
| `/grant <id> <days>` | админ | Продлить подписку пользователя |
| `/ban <id>` / `/unban <id>` | админ | Отключить / включить пользователя |

Список администраторов — это Telegram user ID через запятую в `TELEGRAM_ADMINS`.
Свой ID можно узнать у бота [@userinfobot](https://t.me/userinfobot).

### 🚀 One-tap импорт в клиент

В ответе на `/sub` и `/start` бот добавляет inline-кнопки с **deep-link**’ами,
которые открывают клиент сразу с готовой подпиской — без копи-пасты:

| Кнопка | URL-схема |
|---|---|
| 🚀 Happ (iOS / Android) | `happ://add/<base64url-of-sub-url>` |
| 🤍 v2rayNG (Android) | `v2rayng://install-sub?url=<url-encoded>` |
| 🌊 Streisand (iOS) | `streisand://import/<url-encoded>` |
| 🔒 Hiddify (multi) | `hiddify://import/<url-encoded>` |

Пользователь нажимает 🚀 **Happ** → Telegram спрашивает «Открыть в Happ?» →
приложение само добавляет подписку и подтягивает рабочие серверы.

> Чтобы это работало с мобильника, `PUBLIC_BASE_URL` в `.env` должен указывать
> на публичный домен (HTTPS, не localhost) — иначе Happ не сможет скачать
> подписку с телефона.

---

## 🖥️ Веб-админка

`http://<server>:8080/`  → Basic Auth (`ADMIN_USERNAME` / `ADMIN_PASSWORD`).

- **Дашборд** — счётчики, последние проверки, кнопка «Проверить сейчас».
- **Пользователи** — создание/выключение/удаление, продление, ротация токена,
  одна кнопка «копировать ссылку».
- **Серверы** — таблица всех конфигов, latency, причины последнего сбоя.

UI собран на TailwindCSS через CDN — ничего собирать не нужно, всё работает
сразу после `docker compose up`.

---

## 🌐 Что отдаётся клиенту

`GET /sub/<token>`

```
HTTP/1.1 200 OK
Content-Type: text/plain; charset=utf-8
Profile-Update-Interval: 12
Profile-Title: base64:VlBOIOKAlCB1c2Vy
Subscription-Userinfo: upload=0; download=0; total=0; expire=1735689600

dmxlc3M6Ly91dWlkLTEuLi4Kdmxlc3M6Ly91dWlkLTIuLi4K...
```

Тело — это `base64( "vless://...\nvless://...\n..." )` из всех **валидных**
конфигов. Любой совместимый клиент сам распарсит, обновится через 12 часов и
покажет remaining-traffic / expire-date.

Для отладки доступен «сырой» формат: `GET /sub/<token>/plain`.

---

## 🔧 Переменные окружения

См. полностью прокомментированный `.env.example`. Ключевые:

| Переменная | По умолчанию | Зачем |
|---|---|---|
| `SOURCE_URL` | github raw `vless_lite.txt` | где брать список |
| `CHECK_INTERVAL_SEC` | `300` | период проверки (сек) |
| `CHECK_TIMEOUT_SEC`  | `8`   | таймаут на один сервер |
| `CHECK_CONCURRENCY`  | `16`  | параллельных xray-процессов |
| `MAX_FAILS_BEFORE_DROP` | `3` | сколько подряд сбоев допустимо |
| `PUBLIC_BASE_URL` | `http://localhost:8080` | то, что показывается клиенту |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | `admin`/`admin` | вход в админку |
| `TELEGRAM_TOKEN` | — | токен от @BotFather |
| `TELEGRAM_ADMINS` | — | ID администраторов |
| `SUBSCRIPTION_DAYS_DEFAULT` | `30` | срок подписки при первом `/start` |

---

## 🧪 Локальная проверка одного VLESS

```bash
.venv/bin/python -m shared.xray_check "vless://uuid@host:443?...#name"
# ok=True latency=0.42s err=''
```

---

## ❓ FAQ

**Q. Можно ли использовать свой собственный список (не github)?**
A. Да — в `.env` укажите любой URL, отдающий plain-text список `vless://...`,
   или поднимите свой gist/raw.

**Q. Где хранятся пользователи / токены?**
A. Только в `data/vpn.db` (SQLite). Бэкап — обычным копированием файла,
   например `sqlite3 data/vpn.db ".backup '/backup/vpn-$(date +%F).db'"`.

**Q. Что отдавать клиенту — `/sub/...` или `/sub/.../plain`?**
A. Клиентам — основной `/sub/...` (base64). `/sub/.../plain` — только для
   отладки.

**Q. Можно ли разделить подписки по пользователям (у каждого свой набор серверов)?**
A. Сейчас один общий пул валидных серверов на всех. Расширение тривиально —
   в `db.py` добавить join `user_servers`, в `api/main.py` — фильтр в
   `get_subscription`. Каркас уже под это готов.

**Q. Расход трафика?**
A. Сам проверщик скачивает только `generate_204` (нулевое тело) — десятки
   КБ в сутки. Памяти xray ест ~20-30 МБ на процесс, потому проверка идёт
   батчами по `CHECK_CONCURRENCY`.

---

## ⚠️ Юридическая заметка

Этот софт — оболочка над публичным списком VLESS-серверов. Сам он не предоставляет VPN-серверов и не подключается к чужим сетям без явного запроса пользователя. Используйте только в законных целях своей юрисдикции.

---

## 📜 Лицензия

MIT.
