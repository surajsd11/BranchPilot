#!/bin/sh
# Installs (once) and (re)starts the LSP bridge inside a session's sandbox.
# Run by backend (services/lsp_service.py) as the sandbox's default user, which
# has passwordless sudo; the bridge itself runs as the unprivileged `lsp` user.
#
# Inputs (environment, set by backend on the E2B command -- never argv):
#   LSP_DEPS         exact npm packages; reinstalled only when this changes
#   LSP_CONFIG_JSON  bridge config incl. the per-sandbox secret
#   LSP_PORT         the port the bridge listens on
#
# Idempotent and serialized: two "connect" calls racing each other must not
# run two npm installs into the same directory, so the whole script holds a
# lock and a second caller simply leaves.
set -eu

STAGE=/home/user/.cloudagent-lsp
DIR=/opt/cloudagent-lsp

exec 9>"$STAGE/setup.lock"
if ! flock -n 9; then
  echo "setup already running"
  exit 0
fi

if [ "$(cat "$DIR/.deps" 2>/dev/null || true)" != "$LSP_DEPS" ]; then
  sudo mkdir -p "$DIR"
  cd "$DIR"
  # shellcheck disable=SC2086 -- LSP_DEPS is a space-separated package list on purpose
  sudo npm install --no-audit --no-fund --loglevel=error $LSP_DEPS
  echo "$LSP_DEPS" | sudo tee "$DIR/.deps" >/dev/null
  cd /
fi

# The language servers run as `lsp`: it can read the repo (world-readable
# under /home/user, 755) but not the sandbox user's 0600 files -- above all
# ~/.config/gh/hosts.yml, where the GitHub token lives. A language-server
# exploit therefore cannot take the token.
id lsp >/dev/null 2>&1 || sudo useradd -m -s /usr/sbin/nologin lsp
# The bridge also serves read-only git views of the repo (file list, HEAD
# versions, diffs). The repo is owned by the sandbox user, so git needs to be
# told it is fine for `lsp` to read it.
sudo -u lsp -H git config --global --replace-all safe.directory /home/user/repo

sudo install -o root -g root -m 0644 "$STAGE/bridge.js" "$DIR/bridge.js"
printf '%s' "$LSP_CONFIG_JSON" | sudo -u lsp sh -c 'umask 077; cat > /home/lsp/bridge.json'

# Replace whatever was running (an older version, or a wedged one). Language
# servers are the bridge's children and exit when their stdin closes.
sudo pkill -u lsp 2>/dev/null || true
sleep 0.3
sudo -u lsp -H sh -c "cd /home/lsp && setsid nohup node $DIR/bridge.js /home/lsp/bridge.json >>/home/lsp/bridge.log 2>&1 </dev/null &"

i=0
while [ "$i" -lt 50 ]; do
  if curl -fsS "http://127.0.0.1:$LSP_PORT/healthz" >/dev/null 2>&1; then
    echo "bridge healthy"
    exit 0
  fi
  i=$((i + 1))
  sleep 0.1
done
echo "bridge did not become healthy"
sudo tail -n 20 /home/lsp/bridge.log || true
exit 1
