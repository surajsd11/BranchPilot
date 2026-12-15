# Same shape as backend/Dockerfile -- see that file's comments for why
# the copy order is layered this way. agent_loop has no published port
# on the production VM (Docker-network-only), but still listens on 8001
# for backend's internal RPC calls over the compose network.
FROM python:3.12-slim AS base
RUN pip install --no-cache-dir uv
WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY cloudagent_core/pyproject.toml cloudagent_core/pyproject.toml
COPY backend/pyproject.toml backend/pyproject.toml
COPY agent_loop/pyproject.toml agent_loop/pyproject.toml
RUN uv sync --frozen --package cloudagent-agent-loop --no-install-project

COPY cloudagent_core/ cloudagent_core/
COPY agent_loop/ agent_loop/
RUN uv sync --frozen --package cloudagent-agent-loop

# Deliberately NO `--workers`. Two independent reasons, either sufficient:
#
# 1. It would buy nothing. This service is I/O-bound end to end -- it spends
#    its life awaiting Anthropic and E2B, not burning CPU -- so one event loop
#    multiplexes hundreds of sessions fine. Scale it by adding *machines*,
#    which the claim queue now supports (claude/NewArchitecture.md §5.2).
#
# 2. It would be actively wrong. Worker identity comes from the platform's
#    machine id (`FLY_MACHINE_ID`), and every uvicorn worker in one container
#    would inherit the *same* one. They would each bump the shared epoch at
#    startup and immediately fence each other out -- see §5.3.1. The stable
#    machine id is what makes `release_predecessor_sessions` able to prove a
#    predecessor is gone, and that only holds while one process owns the id.
#
# `--workers 1` explicitly, because leaving the flag out is not enough:
# uvicorn also reads UVICORN_WORKERS from the environment, and this service
# shares `.env.prod` with backend, which sets UVICORN_WORKERS=2 for itself.
# That silently ran two agent_loop processes on one worker id in production,
# one fencing the other out on every restart (claude/Bugs/DB_bugs.md #5). A
# CLI flag beats the environment variable.
CMD ["uv", "run", "--package", "cloudagent-agent-loop", "uvicorn", "app.main:app", \
     "--app-dir", "agent_loop", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
