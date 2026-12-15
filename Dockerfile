FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    RUNBOOKS_DIR=/app/runbooks

WORKDIR /app

# OS security updates and upgraded Python packaging tools (cached before app source)
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --upgrade "pip" "setuptools>=78.1.1" "wheel>=0.46.2" "jaraco.context>=6.1.0"

# Non-root system user (container hardening)
RUN groupadd --system --gid 10001 opspilot && \
    useradd --system --uid 10001 --gid opspilot --create-home opspilot

# Dependency/metadata first for layer caching, then application sources
COPY pyproject.toml README.md ./
COPY app ./app
RUN pip install --no-cache-dir . \
    && rm -rf ./app build ./*.egg-info \
              /usr/local/lib/python*/ensurepip/_bundled/* \
              /root/.cache/pip \
    && (find /usr /var /etc /opt -type f \( -name "*.spdx*" -o -name "*.cdx.json" -o -name "*sbom*.json" \) -print -delete 2>/dev/null || true) \
    && (find /usr -type f -name "*.whl" -print 2>/dev/null || true) \
    && (grep -rnI "70\.3\.0" /usr/local/lib/python* /usr/lib/python* 2>/dev/null | head -n 20 || true)

# Runtime assets that are NOT part of the installed package:
#  - Alembic migrations (the `migrate` service and readiness schema check need them)
#  - Approved runbooks (RAG corpus)
COPY alembic.ini ./alembic.ini
COPY alembic ./alembic
COPY runbooks ./runbooks
RUN chown -R opspilot:opspilot /app

USER opspilot

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
