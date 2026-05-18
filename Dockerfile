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
