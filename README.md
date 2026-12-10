# remote-box (`rbox`)

Tailscale-ready remote Linux build, benchmark, and coding-agent control server and CLI.

Runs a single `systemd --user` daemon (`rboxd.service`) on your remote Linux desktop exposing:
- **`/mcp`**: Streamable HTTP MCP server for AI agents (Claude Code, Antigravity, Codex)
- **`/api/v1/*`**: JSON REST API for the `rbox` CLI and automation scripts

## Features

- **CUBRID benchmark safety**: `host_health` checks `loadavg`, `scaling_governor`, `perf` permissions, and running `cub_*` processes; `exclusive=true` locks out concurrent builds/jobs.
- **Async jobs & PGID cleanup**: builds, tests, and `perf` runs execute in their own process group so timeouts/cancels terminate child `cub_server`/`cub_broker` processes cleanly.
- **Context protection**: logs (`stdout`/`stderr`) and `RBOX_ARTIFACTS_DIR` files are paged by byte offset instead of flooding the caller's context window.
- **Headless agent delegation (`rbox ask` / `agent_run`)**: runs `claude`, `agy`, or `codex` on the remote host with `--output-format json` and returns `session_id` for `--resume`.
- **Worktree sync (`rbox sync` / `worktree_sync`)**: sync via `git`, local WIP `patch`, or fast `rsync` over SSH `ControlMaster`.

## New-Host Setup (Remote Linux Desktop)

Prerequisites: `uv`, `just`, `git`, `tailscale`, and `loginctl enable-linger $USER`.

```sh
git clone <repo> ~/gh/remote-box
cd ~/gh/remote-box
just install
just setup
just doctor
just up
just enable-autostart
just status
```

- Configuration: `~/.config/rbox/config.toml`
- Bearer token (`0600`): `~/.config/rbox/token`
- Job state, logs, artifacts, and `audit.jsonl`: `~/.local/state/rbox/`
- Service unit: `~/.config/systemd/user/rboxd.service`

For accurate `perf` and benchmark measurements on Fedora:

```sh
sudo dnf install -y perf
sudo sysctl -w kernel.perf_event_paranoid=-1
sudo cpupower frequency-set -g performance
```

## Client Setup (Local Workstation)

Copy `~/.config/rbox/token` (`0600`) from the remote host to `~/.config/rbox/token` locally, then configure `~/.config/rbox/config.toml`:

```toml
[client]
default_target = "remote-desktop"

[targets.remote-desktop]
url = "http://100.x.y.z:8780"
ssh_host = "100.x.y.z"
default_cwd = "~/gh/cb/develop"
```

## Everyday CLI Examples

```sh
# Check remote benchmark readiness and locks
rbox health --json

# Push local uncommitted patch to remote worktree
rbox sync ~/gh/cb/CBRD-1234 --mode patch

# Run an exclusive CUBRID build or benchmark
rbox run --cwd ~/gh/cb/develop --exclusive --wait 120 -- just build-and-install

# Read paged logs or artifacts
rbox job logs <job_id> --offset 0 --limit 16384
rbox artifact list <job_id>

# Ask remote claude or agy to profile/analyze locally on the desktop
rbox ask --agent claude --cwd ~/gh/cb/develop --wait 120 "Run perf stat and summarize hotspots"
rbox ask --agent agy --cwd ~/gh/cb/develop --resume <conversation_id> --wait 120 "Follow up"
```

## MCP Client Registration

Replace `<TOKEN>` with the contents of `~/.config/rbox/token`:

- **Claude Code**:
  ```sh
  claude mcp add --transport http remote-box http://100.x.y.z:8780/mcp \
    --header "Authorization: Bearer <TOKEN>"
  ```
- **Antigravity (`agy`)**:
  ```sh
  agy mcp add --type http --header "Authorization: Bearer <TOKEN>" remote-box http://100.x.y.z:8780/mcp
  chmod 600 ~/.gemini/config/mcp_config.json
  ```
- **Codex (`~/.codex/config.toml`)**:
  Configure an HTTP MCP server pointing to `http://100.x.y.z:8780/mcp` with header `Authorization: Bearer <TOKEN>`.
