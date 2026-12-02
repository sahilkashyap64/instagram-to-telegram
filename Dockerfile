FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --shell /usr/sbin/nologin igarchive
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

RUN mkdir -p /data/downloads /data/derivatives \
    && chown -R igarchive:igarchive /data /app

USER igarchive
VOLUME ["/data"]

# No HTTP port required: uses Telegram long polling.
# Pass IGARCHIVE_BOT_TOKEN via --env-file (never bake secrets into the image).
ENTRYPOINT ["python", "-m", "igarchive", "--db", "/data/archive.db", "--config", "/data/config.json"]
CMD ["bot", "--downloads-dir", "/data/downloads"]
