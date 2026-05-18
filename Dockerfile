FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# system deps for xray + tools
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates unzip tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# install python deps first for better cache layering
COPY requirements.txt /app/requirements.txt
RUN pip install -r requirements.txt

# install xray-core
RUN curl -fsSL "https://github.com/XTLS/Xray-core/releases/latest/download/Xray-linux-64.zip" -o /tmp/xray.zip \
    && mkdir -p /app/xray-bin \
    && unzip -o /tmp/xray.zip -d /app/xray-bin xray geoip.dat geosite.dat \
    && chmod +x /app/xray-bin/xray \
    && rm /tmp/xray.zip

# install DB-IP country-lite database (CC-BY 4.0, "IP Geolocation by DB-IP").
# Used by shared/naming.py as a final fallback to map server IPs -> country
# when the upstream label is too generic to parse ("TCP, VK [V.O.I.D]" etc.).
# DB-IP keeps roughly 6 months of monthly drops live, so we try the current
# month first and walk backwards if the build runs at the start of the month
# before that month's file is published.
RUN set -eux; \
    for offset in 0 1 2 3 4 5; do \
        ym=$(date -u -d "${offset} months ago" +%Y-%m); \
        url="https://download.db-ip.com/free/dbip-country-lite-${ym}.mmdb.gz"; \
        if curl -fsSL "$url" -o /tmp/dbip.mmdb.gz; then \
            gunzip -c /tmp/dbip.mmdb.gz > /app/dbip-country-lite.mmdb; \
            rm /tmp/dbip.mmdb.gz; \
            echo "fetched dbip-country-lite-${ym}.mmdb"; \
            break; \
        fi; \
    done; \
    test -s /app/dbip-country-lite.mmdb

# copy code
COPY shared  /app/shared
COPY checker /app/checker
COPY api     /app/api
COPY bot     /app/bot
COPY scripts /app/scripts

ENV DATA_DIR=/data \
    DB_PATH=/data/vpn.db \
    XRAY_BIN=/app/xray-bin/xray

# the data volume lives outside the image
VOLUME ["/data"]

EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "api.main"]
