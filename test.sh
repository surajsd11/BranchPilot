#!/usr/bin/env bash
# Runs every package's test suite: cloudagent_core, backend, agent_loop.
#
# Deliberately three separate `pytest` processes, not one `pytest` run
# from the repo root: `backend/app` and `agent_loop/app` are both
# top-level packages literally named `app`, sharing one workspace venv --
# collecting both into a single process would make `import app` resolve
# to whichever one happened to land first on sys.path, not reliably
# either one. Each package's own pyproject.toml sets
# `pythonpath = ["."]`, which only does the right thing when `pytest` is
# invoked with that package's directory as rootdir -- hence `--directory`
# below, not `pytest backend/tests agent_loop/tests` from here.
#
# Requires Postgres + Redis running locally (`docker compose up -d --wait`,
# same as dev.sh) -- cloudagent_core's tests create/migrate a separate
# `cloudagent_test` database on demand, never touching the dev DB.
#
# Usage:  ./test.sh              (all three packages)
#         ./test.sh backend      (one package only)

set -eo pipefail
cd "$(dirname "$0")"

PACKAGES=(cloudagent_core backend agent_loop)
if [ -n "$1" ]; then
  PACKAGES=("$1")
fi

echo "==> Ensuring Postgres + Redis are up"
docker compose up -d --wait

FAILED=()
for package in "${PACKAGES[@]}"; do
  echo
  echo "==> Testing $package"
  if ! uv run --directory "$package" pytest "${@:2}"; then
    FAILED+=("$package")
  fi
  # The code-navigation bridge runs inside sandboxes under Node, not Python,
  # so its tests are Node's own runner (backend/app/lsp_bridge).
  if [ "$package" = "backend" ]; then
    echo
    echo "==> Testing backend LSP bridge (node)"
    if ! node --test backend/app/lsp_bridge; then
      FAILED+=("lsp_bridge")
    fi
  fi
done

echo
if [ ${#FAILED[@]} -eq 0 ]; then
  echo "==> All packages passed: ${PACKAGES[*]}"
else
  echo "==> Failed: ${FAILED[*]}"
  exit 1
fi
