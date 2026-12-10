#!/usr/bin/env bash
set -euo pipefail

REMOTE_HOST="${1:-${RBOX_REMOTE_HOST:-}}"
if [[ -z "$REMOTE_HOST" ]]; then
  REMOTE_HOST="$(python3 - <<'PY'
import pathlib, tomllib
cfg_path = pathlib.Path.home() / ".config" / "rbox" / "config.toml"
if cfg_path.is_file():
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    target = (data.get("client") or {}).get("default_target")
    tcfg = (data.get("targets") or {}).get(target or "", {})
    print(tcfg.get("ssh_host") or "")
PY
)"
fi
if [[ -z "$REMOTE_HOST" ]]; then
  echo "Usage: $0 <ssh-host> [remote-dir]" >&2
  echo "Or set RBOX_REMOTE_HOST or targets.<default_target>.ssh_host in ~/.config/rbox/config.toml." >&2
  exit 2
fi

REMOTE_DIR="${2:-~/gh/remote-box}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SSH_OPTS=(-x -o BatchMode=yes -o ConnectTimeout=10)

echo "Syncing $REPO_DIR -> ${REMOTE_HOST}:${REMOTE_DIR} ..."
ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "mkdir -p $REMOTE_DIR"
rsync -az --delete \
  --exclude '.git' \
  --exclude '.venv' \
  --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  --exclude '.ruff_cache' \
  -e "ssh -x -o BatchMode=yes" \
  "$REPO_DIR/" "${REMOTE_HOST}:${REMOTE_DIR}/"

echo "Installing, configuring, and starting rboxd on $REMOTE_HOST ..."
ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "
  export PATH=\"\$HOME/.local/bin:/home/linuxbrew/.linuxbrew/bin:\$HOME/.local/share/mise/shims:/usr/local/bin:/usr/bin:/bin\"
  cd $REMOTE_DIR
  just install
  just setup
  just enable-autostart
  just restart
  just status
"
