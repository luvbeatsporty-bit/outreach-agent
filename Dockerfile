# Stage 2A / AUD-P0-01 + Stage 3.5-G: whitelist-only copy + non-root runtime.
# No secrets, databases, or customer data are copied into any image layer.
FROM python:3.12-slim

# Node.js is the authoritative runtime for vendor reply-gate rules (AUD-P1-06).
RUN apt-get update && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 outreach \
    && useradd --system --uid 10001 --gid outreach --home /app --no-create-home outreach \
    && mkdir -p /app/data /app/tmp \
    && chown -R outreach:outreach /app/data /app/tmp \
    && chmod 750 /app/data /app/tmp

WORKDIR /app
ENV PYTHONPATH=/app \
    DATABASE_PATH=/app/data/outreach.db \
    LIVE_SEND=false \
    PYTHONDONTWRITEBYTECODE=1 \
    TMPDIR=/app/tmp

COPY pyproject.toml .env.example README.md ./
COPY app/ ./app/
COPY vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js ./vendor/fjd-reply-monitor-feishu/scripts/fjd_reply_monitor_shared_rules.js
COPY vendor/fjd-authorized-bulk-email/scripts/validate_authorization.py ./vendor/fjd-authorized-bulk-email/scripts/validate_authorization.py
COPY data/campaign.config.example.json ./data/campaign.config.example.json

# Runtime database is supplied by a mounted volume (see docker-compose.yml).
VOLUME ["/app/data"]
USER 10001:10001
CMD ["python", "-m", "app", "validate"]
