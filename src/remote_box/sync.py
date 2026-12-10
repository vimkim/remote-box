"""Server-side git/patch sync and client-side WIP patch / rsync helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from .errors import RboxError


def _run_git(cwd: Path, args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def sync_worktree(
    allowed_roots: list[Path],
    worktree_path: str,
    *,
    mode: str = "git",
    ref: str | None = None,
    patch_text: str | None = None,
    remote: str = "origin",
    clean: bool = False,
) -> dict[str, Any]:
    """Sync a remote git worktree via git fetch/checkout or patch application."""
    if mode not in ("git", "patch"):
        raise RboxError(code="INVALID_SYNC_MODE", message=f"Unsupported sync mode: {mode}", http_status=400)

    resolved = Path(worktree_path).expanduser().resolve()
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise RboxError(
            code="PATH_FORBIDDEN",
            message=f"Worktree {resolved} is outside allowed_roots.",
            http_status=403,
        )
    if not (resolved / ".git").exists():
        raise RboxError(
            code="NOT_A_GIT_REPO",
            message=f"{resolved} is not a git worktree.",
            http_status=400,
        )

    status = _run_git(resolved, ["status", "--porcelain"])
    is_dirty = bool(status.stdout.strip())
    if is_dirty:
        if not clean:
            raise RboxError(
                code="DIRTY_WORKTREE",
                message=f"Remote worktree {resolved} has uncommitted changes.",
                fix="Pass clean=true / --clean to reset before syncing.",
                http_status=409,
            )
        reset = _run_git(resolved, ["reset", "--hard", "HEAD"])
        if reset.returncode != 0:
            raise RboxError(code="GIT_RESET_FAILED", message=reset.stderr.strip(), http_status=500)
        _run_git(resolved, ["clean", "-fd"])

    if mode == "git":
        fetch = _run_git(resolved, ["fetch", remote])
        if fetch.returncode != 0:
            raise RboxError(code="GIT_FETCH_FAILED", message=fetch.stderr.strip(), http_status=500)
        if ref:
            co = _run_git(resolved, ["checkout", ref])
            if co.returncode != 0:
                raise RboxError(code="GIT_CHECKOUT_FAILED", message=co.stderr.strip(), http_status=400)
        else:
            pull = _run_git(resolved, ["pull", "--ff-only"])
            if pull.returncode != 0:
                raise RboxError(code="GIT_PULL_FAILED", message=pull.stderr.strip(), http_status=409)

    if mode == "patch":
        if ref:
            co = _run_git(resolved, ["checkout", ref])
            if co.returncode != 0:
                raise RboxError(code="GIT_CHECKOUT_FAILED", message=co.stderr.strip(), http_status=400)
        if patch_text and patch_text.strip():
            apply_res = _run_git(resolved, ["apply", "--3way"], input_text=patch_text)
            if apply_res.returncode != 0:
                apply_res = _run_git(resolved, ["apply"], input_text=patch_text)
            if apply_res.returncode != 0:
                raise RboxError(
                    code="PATCH_APPLY_FAILED",
                    message=apply_res.stderr.strip() or "Failed to apply patch.",
                    http_status=409,
                )

    head = _run_git(resolved, ["rev-parse", "--short", "HEAD"]).stdout.strip()
    branch = _run_git(resolved, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    dirty_after = bool(_run_git(resolved, ["status", "--porcelain"]).stdout.strip())
    return {
        "worktree": str(resolved),
        "mode": mode,
        "branch": branch,
        "head": head,
        "dirty": dirty_after,
    }


def build_local_patch(local_dir: Path) -> str:
    """Capture local uncommitted git diff against HEAD."""
    res = _run_git(local_dir, ["diff", "HEAD"])
    if res.returncode != 0:
        raise RboxError(
            code="LOCAL_GIT_DIFF_FAILED",
            message=res.stderr.strip() or f"Failed to run git diff in {local_dir}",
            fix="Ensure the local directory is inside a git repository.",
        )
    return res.stdout


def sync_via_rsync(
    local_dir: Path,
    *,
    ssh_host: str,
    remote_dir: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Fast incremental rsync over SSH ControlMaster (skipping .git, build*, .venv, .cache)."""
    if not ssh_host:
        raise RboxError(
            code="SSH_HOST_MISSING",
            message="Target has no ssh_host configured for rsync mode.",
            fix="Set ssh_host in ~/.config/rbox/config.toml or use --mode patch/git.",
        )
    src = str(local_dir.resolve()).rstrip("/") + "/"
    dst = f"{ssh_host}:{remote_dir.rstrip('/')}/"
    ssh_cmd = (
        "ssh -x -o BatchMode=yes -o ControlMaster=auto -o ControlPath=~/.ssh/ctl-rbox-%r@%h:%p -o ControlPersist=10m"
    )
    cmd = [
        "rsync",
        "-az",
        "--delete",
        "--exclude",
        ".git",
        "--exclude",
        "build*",
        "--exclude",
        ".venv",
        "--exclude",
        ".cache",
        "-e",
        ssh_cmd,
    ]
    if dry_run:
        cmd.append("--dry-run")
    cmd.extend([src, dst])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    if res.returncode != 0:
        raise RboxError(
            code="RSYNC_FAILED",
            message=res.stderr.strip() or f"rsync failed with exit {res.returncode}",
        )
    return {
        "mode": "rsync",
        "local_dir": str(local_dir.resolve()),
        "remote_dir": remote_dir,
        "ssh_host": ssh_host,
        "dry_run": dry_run,
    }
