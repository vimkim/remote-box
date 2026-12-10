#!/usr/bin/env bash
set -euo pipefail

RBOX_BIN="$(command -v rbox || echo "$HOME/.local/bin/rbox")"
if [[ ! -x "$RBOX_BIN" ]]; then
  echo "Error: rbox executable not found. Run 'just install' first." >&2
  exit 1
fi

"$RBOX_BIN" doctor

if command -v tailscale >/dev/null 2>&1; then
  TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
  echo "Tailscale IPv4: ${TS_IP:-NOT_CONNECTED}"
fi

if systemctl --user list-unit-files rboxd.service >/dev/null 2>&1; then
  ACTIVE="$(systemctl --user is-active rboxd.service 2>/dev/null || true)"
  ENABLED="$(systemctl --user is-enabled rboxd.service 2>/dev/null || true)"
  echo "systemd rboxd.service: active=${ACTIVE:-unknown} enabled=${ENABLED:-unknown}"
fi
