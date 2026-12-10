"""Configuration loading, precedence, and token management."""

from __future__ import annotations

import os
import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

from .errors import EXIT_CONFIG_ERROR, RboxError

DEFAULT_ALLOWED_ROOTS = ["~/gh", "~/my-cubrid", "/tmp"]
DEFAULT_BLOCKED_PATTERNS = [
    r"(^|\s)rm\s+-rf\s+/(\s|$)",
    r"(^|\s)(shutdown|reboot|poweroff|halt)(\s|$)",
    r"(^|\s)mkfs(\.\w+)?(\s|$)",
    r":\(\)\s*\{",
]


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "rbox"


def default_state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "rbox"


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8780
    state_dir: Path = field(default_factory=default_state_dir)
    token_file: Path = field(default_factory=lambda: default_config_dir() / "token")
    allowed_roots: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_ROOTS))
    blocked_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_BLOCKED_PATTERNS))
    default_timeout_sec: int = 3600

    def resolved_allowed_roots(self) -> list[Path]:
        return [Path(p).expanduser().resolve() for p in self.allowed_roots]


@dataclass
class TargetConfig:
    name: str
    url: str
    ssh_host: str = ""
    token_file: Path = field(default_factory=lambda: default_config_dir() / "token")
    default_cwd: str = "~/gh/cb/develop"


@dataclass
class ClientConfig:
    default_target: str = "default"
    timeout_sec: float = 30.0
    targets: dict[str, TargetConfig] = field(default_factory=dict)


@dataclass
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    client: ClientConfig = field(default_factory=ClientConfig)
    config_path: Path | None = None


def _read_toml_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RboxError(
            code="CONFIG_INVALID",
            message=f"Failed to parse config file {path}: {exc}",
            fix=f"Fix TOML syntax in {path} or remove it to use defaults.",
            exit_code=EXIT_CONFIG_ERROR,
        ) from exc
    if not isinstance(data, dict):
        return {}
    return data


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def _find_project_config(start_dir: Path | None = None) -> Path | None:
    cur = (start_dir or Path.cwd()).resolve()
    for parent in (cur, *cur.parents):
        candidate = parent / ".rbox.toml"
        if candidate.is_file():
            return candidate
    return None


def load_config(
    *,
    config_path: Path | None = None,
    cwd: Path | None = None,
) -> AppConfig:
    """Load config with precedence: env > project .rbox.toml > user config > defaults."""
    user_cfg_path = config_path or (default_config_dir() / "config.toml")
    project_cfg_path = _find_project_config(cwd)

    merged: dict[str, Any] = {}
    if user_cfg_path.exists():
        merged = _deep_merge(merged, _read_toml_file(user_cfg_path))
    if project_cfg_path is not None:
        merged = _deep_merge(merged, _read_toml_file(project_cfg_path))

    srv_raw = merged.get("server", {})
    srv = ServerConfig(
        host=str(os.environ.get("RBOX_HOST") or srv_raw.get("host") or "0.0.0.0"),
        port=int(os.environ.get("RBOX_PORT") or srv_raw.get("port") or 8780),
        state_dir=Path(
            os.environ.get("RBOX_STATE_DIR") or srv_raw.get("state_dir") or default_state_dir()
        ).expanduser(),
        token_file=Path(
            os.environ.get("RBOX_TOKEN_FILE") or srv_raw.get("token_file") or (default_config_dir() / "token")
        ).expanduser(),
        allowed_roots=list(srv_raw.get("allowed_roots") or DEFAULT_ALLOWED_ROOTS),
        blocked_patterns=list(srv_raw.get("blocked_patterns") or DEFAULT_BLOCKED_PATTERNS),
        default_timeout_sec=int(srv_raw.get("default_timeout_sec") or 3600),
    )

    cli_raw = merged.get("client", {})
    targets_raw = merged.get("targets", {})
    targets: dict[str, TargetConfig] = {}
    for name, t in targets_raw.items():
        if not isinstance(t, dict) or not t.get("url"):
            continue
        targets[name] = TargetConfig(
            name=name,
            url=str(t["url"]).rstrip("/"),
            ssh_host=str(t.get("ssh_host") or ""),
            token_file=Path(t.get("token_file") or srv.token_file).expanduser(),
            default_cwd=str(t.get("default_cwd") or "~/gh/cb/develop"),
        )

    cli = ClientConfig(
        default_target=str(os.environ.get("RBOX_TARGET") or cli_raw.get("default_target") or "default"),
        timeout_sec=float(cli_raw.get("timeout_sec") or 30.0),
        targets=targets,
    )

    active_path = project_cfg_path or (user_cfg_path if user_cfg_path.exists() else None)
    return AppConfig(server=srv, client=cli, config_path=active_path)


def resolve_target(
    config: AppConfig,
    *,
    target_name: str | None = None,
    url_override: str | None = None,
    token_file_override: Path | None = None,
) -> TargetConfig:
    """Resolve remote target URL, ssh_host, and token path."""
    env_url = os.environ.get("RBOX_URL")
    effective_url = (url_override or env_url or "").strip().rstrip("/")
    chosen = target_name or config.client.default_target

    if chosen in config.client.targets:
        base = config.client.targets[chosen]
        return TargetConfig(
            name=base.name,
            url=effective_url or base.url,
            ssh_host=base.ssh_host,
            token_file=token_file_override or base.token_file,
            default_cwd=base.default_cwd,
        )

    if effective_url:
        return TargetConfig(
            name=chosen or "custom",
            url=effective_url,
            ssh_host="",
            token_file=token_file_override or config.server.token_file,
        )

    raise RboxError(
        code="TARGET_NOT_CONFIGURED",
        message=f"Target {chosen!r} is not configured and no --url / RBOX_URL was provided.",
        fix=(f"Add [targets.{chosen}] in {default_config_dir() / 'config.toml'} or pass --url http://<host>:8780."),
        exit_code=EXIT_CONFIG_ERROR,
    )


def ensure_token(token_file: Path) -> tuple[Path, bool]:
    """Ensure a 0600 bearer token file exists; return (path, created)."""
    path = token_file.expanduser()
    if path.exists():
        os.chmod(path, 0o600)
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (token + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return path, True


def load_token(token_file: Path) -> str:
    """Read bearer token from disk (0600 file or RBOX_TOKEN env if set)."""
    env_tok = os.environ.get("RBOX_TOKEN", "").strip()
    if env_tok:
        return env_tok
    path = token_file.expanduser()
    if not path.is_file():
        raise RboxError(
            code="TOKEN_MISSING",
            message=f"Bearer token file not found: {path}",
            fix="Run `rbox init-token` on the server and copy the 0600 token file locally.",
            exit_code=EXIT_CONFIG_ERROR,
        )
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise RboxError(
            code="TOKEN_EMPTY",
            message=f"Bearer token file is empty: {path}",
            fix=f"Remove {path} and run `rbox init-token`.",
            exit_code=EXIT_CONFIG_ERROR,
        )
    return token


def write_config_toml(path: Path, data: dict[str, Any]) -> None:
    """Write TOML configuration safely with 0644 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tomli_w.dumps(data), encoding="utf-8")
