host := env_var_or_default("HOST", "0.0.0.0")
port := env_var_or_default("PORT", "8780")

[private]
default:
    @just --list

# Install rbox CLI globally via uv tool
install:
    uv tool install --reinstall --force .

# Sync local dev virtualenv and dependencies
sync:
    uv sync

# Set up config, 0600 bearer token, and systemd user unit (does not start)
setup:
    utils/setup-systemd.sh

# Check prerequisites, systemd linger, and benchmark readiness
doctor:
    utils/doctor.sh

# Start rboxd user service
up:
    systemctl --user start rboxd.service

# Stop rboxd user service
down:
    systemctl --user stop rboxd.service

# Restart rboxd user service
restart:
    systemctl --user restart rboxd.service

# Show rboxd service status (read-only)
status:
    systemctl --user status rboxd.service --no-pager || true

# Tail rboxd user service logs
logs *args:
    journalctl --user -u rboxd.service -n 80 --no-pager {{args}}

# Run rboxd in foreground (remote-reachable bind)
serve:
    uv run rbox serve --host {{host}} --port {{port}}

# Enable rboxd autostart at boot
enable-autostart:
    systemctl --user enable rboxd.service

# Disable rboxd autostart at boot
disable-autostart:
    systemctl --user disable rboxd.service

# Run pytest test suite
test *args:
    uv run pytest -v {{args}}

# Run ruff linter
lint:
    uv run ruff check src tests

# Format code with ruff
fmt:
    uv run ruff format src tests

# Run lint and tests
check:
    uv run ruff check src tests
    uv run pytest -q

# Deploy repo to configured remote host and restart rboxd
remote-deploy:
    utils/deploy-remote.sh

# Query remote host health via rbox CLI
remote-health:
    rbox health
