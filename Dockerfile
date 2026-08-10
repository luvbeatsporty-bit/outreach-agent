FROM python:3.12-slim
WORKDIR /app
COPY . .
ENV PYTHONPATH=/app DATABASE_PATH=/app/data/outreach.db LIVE_SEND=false
CMD ["python", "-m", "app", "validate"]
