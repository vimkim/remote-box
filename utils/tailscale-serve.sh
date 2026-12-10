#!/usr/bin/env bash
set -euo pipefail

ACTION="${1:-status}"
PORT="${PORT:-8780}"

case "$ACTION" in
  enable)
    tailscale serve --bg "http://127.0.0.1:${PORT}"
    ;;
  disable)
    tailscale serve reset
    ;;
  status)
    tailscale serve status
    ;;
  *)
    echo "Usage: $0 {enable|disable|status}" >&2
    exit 2
    ;;
esac
