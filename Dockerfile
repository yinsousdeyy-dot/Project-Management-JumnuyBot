# JumnuyBot worker image (Phase A production hardening).
#
# Python 3.12 matches the CI matrix (3.11/3.12) and is the version the Docker
# image is proven on. The local development venv may be newer; the worker does
# not depend on it.
FROM python:3.12-slim

# Unbuffered stdout/stderr so `docker logs` shows lines immediately, and no
# .pyc files so the image stays reproducible and read-only friendly.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HEALTH_PORT=8080

WORKDIR /app

# Runtime dependencies only. requirements.txt is the single source of truth and
# deliberately excludes requirements-dev.txt (pytest, ruff, mypy stay out).
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY main.py ./

# Non-root runtime user. /data is the bind-mount target for the SQLite file, so
# the worker (not root) must own it.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown -R app:app /app /data

USER app

EXPOSE 8080

# Liveness probe: /health/live answers 200 whenever the process is serving.
# Orchestrators should use /health/ready (503 while degraded) for readiness.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('HEALTH_PORT', '8080') + '/health/live', timeout=4).read()"]

CMD ["python", "-m", "src.main_bot"]
