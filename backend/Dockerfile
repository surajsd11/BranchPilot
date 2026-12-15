# Multi-stage uv-workspace build for the `backend` service. Copy order
# below is deliberate: pyproject.toml/lock files first + a project-less
# `uv sync` so Docker's layer cache only invalidates on real dependency
# changes, not on every source edit.
FROM python:3.12-slim AS base
RUN pip install --no-cache-dir uv
WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY cloudagent_core/pyproject.toml cloudagent_core/pyproject.toml
COPY backend/pyproject.toml backend/pyproject.toml
COPY agent_loop/pyproject.toml agent_loop/pyproject.toml
RUN uv sync --frozen --package cloudagent-backend --no-install-project

COPY cloudagent_core/ cloudagent_core/
COPY backend/ backend/
RUN uv sync --frozen --package cloudagent-backend

# `--workers` is worth having here: `GET /api/sessions` is CPU-bound Python
# (dependency resolution, ORM materialisation, Pydantic serialisation -- see
# claude/NewArchitecture.md §16), so a single event loop saturates one core
# while the others idle.
#
# Sized to the VM, not to a benchmark. This is a 2-vCPU B-series box, and the
# backend container is capped at 512m: four workers at ~120MB each sits right
# on that cap, and four CPU-bound processes on two cores mostly just
# context-switch. Two is the honest number here. Override for a bigger host:
#
#     UVICORN_WORKERS=4 docker compose ... up -d
#
# NOTE on the connection budget: every worker builds its own pool, so
# `workers x (DB_POOL_SIZE + DB_MAX_OVERFLOW)` must stay under the server's
# max_connections alongside agent_loop's. At the defaults (10+5) two workers
# plus agent_loop is 45 of 100.
#
# `exec` so uvicorn becomes PID 1 and receives SIGTERM directly -- without it
# the shell swallows the signal and compose waits out its full stop timeout on
# every deploy.
CMD ["sh", "-c", "exec uv run --package cloudagent-backend uvicorn app.main:app \
     --app-dir backend --host 0.0.0.0 --port 8000 --workers ${UVICORN_WORKERS:-2}"]
