# Production container specification for Agent 1 (Universal Exhibitor Scraper)
# IMPORTANT: Deployment MUST run with --workers 1 (single-process mode) because
# ProgressTracker and JOB_STORE are in-memory, process-local stores.
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Install runtime dependencies
COPY requirements.txt /app/requirements.txt
RUN pip install --upgrade pip && \
    pip install -r /app/requirements.txt && \
    python -m playwright install chromium --with-deps

COPY app /app/app
COPY main.py run_cli.py run_ui.py /app/

# Persistent export directory for JSON/XLSX job artifacts
RUN mkdir -p /app/output/exports
ENV EXPORT_DIR=/app/output/exports

# Fail-closed defaults; configure staging/production DB explicitly at runtime
ENV ENABLE_DB_PERSISTENCE=false \
    DB_FAILURE_POLICY=lenient \
    POSTGRES_SCHEMA=exhibitor_scraper \
    POSTGRES_MIN_CONN=1 \
    POSTGRES_MAX_CONN=10 \
    POSTGRES_CONNECT_TIMEOUT=15.0

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

# Single-worker Uvicorn with graceful shutdown timeout
CMD ["uvicorn", "app.ui.server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--timeout-graceful-shutdown", "30"]
