"""FastMCP tool definitions delegating directly to core remote-box handlers."""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from .agents import start_agent_job
from .config import ServerConfig
from .host import collect_host_health
from .jobs import JobManager
from .sync import sync_worktree


def create_mcp_server(config: ServerConfig, manager: JobManager) -> FastMCP:
    """Create FastMCP instance exposing all remote-box control tools at /mcp."""
    mcp = FastMCP(
        "remote-box",
        instructions=(
            "Remote Linux build, benchmark, and coding-agent control gateway. "
            "Check host_health before running exclusive benchmarks; use job_logs/artifact_read "
            "for paged access instead of dumping large outputs."
        ),
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool()
    def host_health() -> dict[str, Any]:
        """Inspect remote CPU, memory, loadavg, governor, perf permissions, cub_* procs, and locks."""
        return collect_host_health(manager.locks.snapshot())

    @mcp.tool()
    def worktree_sync(
        worktree_path: str,
        mode: str = "git",
        ref: str | None = None,
        patch_text: str | None = None,
        remote: str = "origin",
        clean: bool = False,
    ) -> dict[str, Any]:
        """Sync a remote git worktree using git fetch/checkout (mode='git') or patch (mode='patch')."""
        return sync_worktree(
            config.resolved_allowed_roots(),
            worktree_path,
            mode=mode,
            ref=ref,
            patch_text=patch_text,
            remote=remote,
            clean=clean,
        )

    @mcp.tool()
    def job_start(
        command: list[str],
        cwd: str,
        exclusive: bool = False,
        lock_key: str | None = None,
        timeout_sec: int | None = None,
        wait_sec: float = 0.0,
    ) -> dict[str, Any]:
        """Start a command asynchronously (set exclusive=True for benchmarks; wait_sec>0 to block briefly)."""
        return manager.start_job(
            argv=command,
            cwd=cwd,
            exclusive=exclusive,
            lock_key=lock_key,
            timeout_sec=timeout_sec,
            wait_sec=wait_sec,
        )

    @mcp.tool()
    def job_list(running_only: bool = False, limit: int = 30) -> dict[str, Any]:
        """List recent or currently running jobs and active locks."""
        return manager.list_jobs(running_only=running_only, limit=limit)

    @mcp.tool()
    def job_status(job_id: str, wait_sec: float = 0.0, tail: int = 30) -> dict[str, Any]:
        """Get status, exit code, duration, last N stdout/stderr lines, and artifacts of a job."""
        if wait_sec > 0:
            manager.wait_for_job(job_id, timeout_sec=wait_sec)
        return manager.get_job_status(job_id, tail=tail)

    @mcp.tool()
    def job_logs(
        job_id: str,
        stream: str = "stdout",
        offset: int = 0,
        limit: int = 16384,
    ) -> dict[str, Any]:
        """Read a paged chunk of job stdout or stderr logs starting at byte offset."""
        return manager.read_logs(job_id, stream=stream, offset=offset, limit=limit)

    @mcp.tool()
    def job_cancel(job_id: str, stop_cubrid: bool = False) -> dict[str, Any]:
        """Terminate a running job by process group (PGID) and optionally run `cubrid service stop`."""
        return manager.cancel_job(job_id, stop_cubrid=stop_cubrid)

    @mcp.tool()
    def artifact_list(job_id: str) -> dict[str, Any]:
        """List artifact files saved in RBOX_ARTIFACTS_DIR for a job."""
        return manager.list_artifacts(job_id)

    @mcp.tool()
    def artifact_read(
        job_id: str,
        relpath: str,
        offset: int = 0,
        limit: int = 65536,
    ) -> dict[str, Any]:
        """Read a job artifact file with byte-offset paging."""
        return manager.read_artifact(job_id, relpath, offset=offset, limit=limit)

    @mcp.tool()
    def agent_run(
        agent: str,
        prompt: str,
        cwd: str,
        resume: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        exclusive: bool = False,
        wait_sec: float = 0.0,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        """Run a remote headless coding agent (claude, agy, or codex) as an async job."""
        return start_agent_job(
            manager,
            agent=agent,
            prompt=prompt,
            cwd=cwd,
            resume=resume,
            model=model,
            effort=effort,
            exclusive=exclusive,
            timeout_sec=timeout_sec,
            wait_sec=wait_sec,
        )

    return mcp
