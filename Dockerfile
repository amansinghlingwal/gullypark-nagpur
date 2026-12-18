# GullyPark Nagpur - one small container, no build step for the front end.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    GULLYPARK_DB=/data/gullypark.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py database.py security.py ./
COPY templates ./templates
COPY static ./static

# Run as an ordinary user; only /data (the SQLite file) is writable.
RUN useradd --create-home --uid 10001 gully \
    && mkdir /data \
    && chown gully:gully /data
USER gully

EXPOSE 8000

# The host supplies PORT (Render: 10000). Locally it stays 8000.
CMD ["sh", "-c", "exec python -m uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
