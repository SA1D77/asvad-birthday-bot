# syntax=docker/dockerfile:1
# ASVAD Birthday Bot — production image (linux/amd64 and linux/arm64).
# For fully reproducible builds pin the base image by digest, e.g. python:3.12-slim@sha256:<digest>.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    BACKUP_DIR=/backups

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    # UID/GID 10001 matches the previous version of the bot, so the existing volume stays writable.
    && groupadd -g 10001 app \
    && useradd -u 10001 -g app -M -s /usr/sbin/nologin app \
    && mkdir -p /data /backups \
    && chown app:app /data /backups \
    && chmod 700 /data /backups

COPY birthday_bot ./birthday_bot

USER app

# Healthy = scheduler heartbeat is fresh (< 3 min) and the database opens read-only.
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-m", "birthday_bot.healthcheck"]

# SIGTERM triggers a graceful shutdown (polling stops, in-flight send finishes, DB closes).
STOPSIGNAL SIGTERM

CMD ["python", "-m", "birthday_bot"]
