# Agent 1 — Deployment & Operations Guide

## 1. Process Model & Single-Worker Constraint

`ProgressTracker` (`app/core/progress.py`) and `JOB_STORE` (`app/ui/server.py`) store active job state in **process-local memory** protected by `threading.Lock()`.

- **Supported:** Single application worker process (`uvicorn app.ui.server:app --workers 1`). FastAPI executes sync scrape routes in its threadpool, allowing concurrent jobs within a single process with isolated `job_id` state.
- **Unsupported:** Multiple OS worker processes (`--workers > 1` or Gunicorn multi-worker) without externalizing `ProgressTracker` and `JOB_STORE` to Redis/PostgreSQL. Using multiple workers will cause `404`/stale `/api/scrape/progress` polling when requests hit different workers.

## 2. Job Identifier Reuse Policy

- Custom `job_id` values must match `^[a-zA-Z0-9_-]{4,64}$`.
- Active or already-completed `job_id`s in `JOB_STORE` or `ProgressTracker` are atomically rejected with `409 Conflict` via `ProgressTracker.try_reserve()`.
- For database persistence, non-UUID external `job_id` strings are deterministically mapped to a PostgreSQL `UUID` via `to_db_job_uuid()` (`uuid.uuid5`) and preserved in `scrape_jobs.observability["external_job_id"]`.

## 3. Environment Configuration Reference (Single Source of Truth)

| Variable | Default | Description |
|---|---|---|
| `ENABLE_DB_PERSISTENCE` | `false` (`DatabaseIsolationGuard`) | Master flag enabling PostgreSQL persistence (`true`/`false`). |
| `DATABASE_URL` | unset | PostgreSQL connection URI (or `POSTGRES_HOST`/`POSTGRES_PORT`/`POSTGRES_DB`/`POSTGRES_USER`/`POSTGRES_PASSWORD`). |
| `POSTGRES_SCHEMA` | `exhibitor_scraper` | Target PostgreSQL schema (`app/db/schema.sql`). |
| `POSTGRES_MIN_CONN` / `POSTGRES_MAX_CONN` | `1` / `10` | `psycopg_pool` bounds. |
| `POSTGRES_CONNECT_TIMEOUT` | `5.0` | Connection timeout in seconds. |
| `DB_FAILURE_POLICY` | `lenient` | `lenient` (warn & return `db_status="FAILED"`) or `strict` (raise). |
| `STRICT_DB_ISOLATION` | `false` | Forces test-mode cloud pattern blocking outside pytest. |
| `ALLOW_DOCKER_TEST_DB` | `false` | Authorizes isolated Docker Postgres host `postgres-test-isolated` on `172.28.0.0/16`. |
| `ALLOW_CLOUD_TEST_DB` | `false` | Canonical test-mode override (note: legacy `ALLOW_CLOUD_DB` is **unused** by `DatabaseIsolationGuard`). |
| `EXPORT_DIR` | `~/.gemini/antigravity/scratch/exports` | Directory for cached JSON/XLSX job artifacts. |

## 4. Health & Readiness Endpoints

- `GET /health` — Process liveness probe (`200 OK`, no DB/scraper calls, zero secrets exposed).
- `GET /readyz` — Readiness probe (`200 OK` with `database: "disabled"` when DB persistence is off, or `database: "connected"` when `ping()` succeeds; `503 Service Unavailable` when enabled DB is unreachable).

## 5. Docker Build & Run (Untested in container runtime unless built/run in target CI)

```bash
docker build -t universal-exhibitor-agent:rc .
docker run --rm -p 8000:8000 -e ENABLE_DB_PERSISTENCE=false universal-exhibitor-agent:rc
```
