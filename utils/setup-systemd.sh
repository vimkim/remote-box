#!/usr/bin/env bash
set -euo pipefail

CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/rbox"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_PATH="$UNIT_DIR/rboxd.service"
CONFIG_PATH="$CONFIG_DIR/config.toml"

RBOX_BIN="$(command -v rbox || true)"
if [[ -z "$RBOX_BIN" ]]; then
  RBOX_BIN="$HOME/.local/bin/rbox"
fi
if [[ ! -x "$RBOX_BIN" ]]; then
  echo "Error: rbox executable not found at $RBOX_BIN. Run 'just install' first." >&2
  exit 1
fi

"$RBOX_BIN" init-token --quiet

if [[ ! -f "$CONFIG_PATH" ]]; then
  mkdir -p "$CONFIG_DIR"
  chmod 700 "$CONFIG_DIR"
  BIND_HOST="0.0.0.0"
  if command -v tailscale >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
    if [[ -n "$TS_IP" ]]; then
      BIND_HOST="$TS_IP"
    fi
  fi
  cat >"$CONFIG_PATH" <<EOF
[server]
host = "$BIND_HOST"
port = 8780
allowed_roots = ["~/gh", "~/my-cubrid", "/tmp"]

[client]
default_target = "remote-desktop"

[targets.remote-desktop]
url = "http://${BIND_HOST}:8780"
ssh_host = "${BIND_HOST}"
default_cwd = "~/gh/cb/develop"
EOF
  echo "Created $CONFIG_PATH (server.host=$BIND_HOST)"
else
  echo "Preserved existing $CONFIG_PATH"
fi

mkdir -p "$UNIT_DIR"
cat >"$UNIT_PATH" <<EOF
[Unit]
Description=remote-box daemon (HTTP API + Streamable HTTP MCP)
After=network-online.target

[Service]
Type=simple
Environment="PATH=$HOME/.local/bin:/home/linuxbrew/.linuxbrew/bin:$HOME/.local/share/mise/shims:/usr/local/bin:/usr/bin:/bin"
ExecStart=$RBOX_BIN serve
Restart=on-failure
RestartSec=3
TimeoutStopSec=15

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
echo "Installed $UNIT_PATH (not started; run 'just up' to start)"
