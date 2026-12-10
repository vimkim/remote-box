"""Unified ASGI server exposing /api/v1/* REST endpoints and /mcp Streamable HTTP."""

from __future__ import annotations

import contextlib
import fcntl
import hmac
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from . import __version__
from .agents import start_agent_job
from .config import ServerConfig, load_token
from .errors import EXIT_DOMAIN_FAILURE, RboxError
from .host import collect_host_health
from .jobs import JobManager
from .mcp_tools import create_mcp_server
from .sync import sync_worktree


def _error_response(err: RboxError) -> JSONResponse:
    return JSONResponse({"ok": False, "error": err.to_dict()}, status_code=err.http_status)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Require Authorization: Bearer <token> on all routes except GET /healthz."""

    def __init__(self, app: Any, token: str) -> None:
        super().__init__(app)
        self.token = token

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        if request.url.path == "/healthz" and request.method == "GET":
            return await call_next(request)
        auth = request.headers.get("authorization", "")
        prefix = "Bearer "
        if not auth.startswith(prefix):
            return JSONResponse(
                {
                    "ok": False,
                    "error": {
                        "code": "UNAUTHORIZED",
                        "message": "Missing Bearer token.",
                        "fix": "Send `Authorization: Bearer <token>` from ~/.config/rbox/token.",
                    },
                },
                status_code=401,
            )
        provided = auth[len(prefix) :].strip()
        if not hmac.compare_digest(provided, self.token):
            return JSONResponse(
                {
                    "ok": False,
                    "error": {
                        "code": "UNAUTHORIZED",
                        "message": "Invalid Bearer token.",
                        "fix": "Ensure client token matches server ~/.config/rbox/token.",
                    },
                },
                status_code=401,
            )
        return await call_next(request)


async def _parse_json_body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise RboxError(code="INVALID_JSON", message=f"Invalid JSON body: {exc}", http_status=400) from exc
    if not isinstance(data, dict):
        raise RboxError(code="INVALID_JSON", message="JSON body must be an object.", http_status=400)
    return data


def create_app(config: ServerConfig, token: str) -> Starlette:
    """Build Starlette app combining REST routes (/api/v1/*) and FastMCP (/mcp)."""
    manager = JobManager(config)
    mcp = create_mcp_server(config, manager)
    mcp_app = mcp.streamable_http_app()

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            try:
                yield
            finally:
                manager.shutdown()

    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "data": {"service": "remote-box", "version": __version__}})

    async def api_health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "data": collect_host_health(manager.locks.snapshot())})

    async def api_sync(request: Request) -> JSONResponse:
        body = await _parse_json_body(request)
        worktree = body.get("worktree_path") or body.get("worktree")
        if not worktree:
            raise RboxError(code="MISSING_FIELD", message="worktree_path is required.", http_status=400)
        res = await anyio.to_thread.run_sync(
            lambda: sync_worktree(
                config.resolved_allowed_roots(),
                str(worktree),
                mode=str(body.get("mode") or "git"),
                ref=body.get("ref"),
                patch_text=body.get("patch_text"),
                remote=str(body.get("remote") or "origin"),
                clean=bool(body.get("clean", False)),
            )
        )
        return JSONResponse({"ok": True, "data": res})

    async def api_jobs_create(request: Request) -> JSONResponse:
        body = await _parse_json_body(request)
        argv = body.get("command")
        cwd = body.get("cwd")
        if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
            raise RboxError(code="MISSING_FIELD", message="command must be a list of strings.", http_status=400)
        if not cwd:
            raise RboxError(code="MISSING_FIELD", message="cwd is required.", http_status=400)
        res = await anyio.to_thread.run_sync(
            lambda: manager.start_job(
                argv=argv,
                cwd=str(cwd),
                exclusive=bool(body.get("exclusive", False)),
                lock_key=body.get("lock_key"),
                timeout_sec=body.get("timeout_sec"),
                wait_sec=float(body.get("wait_sec") or 0.0),
            )
        )
        return JSONResponse({"ok": True, "data": res}, status_code=201)

    async def api_jobs_list(request: Request) -> JSONResponse:
        running_only = request.query_params.get("running") in ("1", "true", "yes")
        limit = int(request.query_params.get("limit") or 30)
        return JSONResponse({"ok": True, "data": manager.list_jobs(running_only=running_only, limit=limit)})

    async def api_job_status(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        wait_sec = float(request.query_params.get("wait") or 0.0)
        tail = int(request.query_params.get("tail") or 30)
        if wait_sec > 0:
            await anyio.to_thread.run_sync(lambda: manager.wait_for_job(job_id, timeout_sec=wait_sec))
        return JSONResponse({"ok": True, "data": manager.get_job_status(job_id, tail=tail)})

    async def api_job_logs(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        stream = request.query_params.get("stream") or "stdout"
        offset = int(request.query_params.get("offset") or 0)
        limit = int(request.query_params.get("limit") or 16384)
        return JSONResponse({"ok": True, "data": manager.read_logs(job_id, stream=stream, offset=offset, limit=limit)})

    async def api_job_cancel(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        body: dict[str, Any] = {}
        if await request.body():
            body = await _parse_json_body(request)
        stop_cubrid = bool(body.get("stop_cubrid", False))
        res = await anyio.to_thread.run_sync(lambda: manager.cancel_job(job_id, stop_cubrid=stop_cubrid))
        return JSONResponse({"ok": True, "data": res})

    async def api_artifacts_list(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        return JSONResponse({"ok": True, "data": manager.list_artifacts(job_id)})

    async def api_artifact_read(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        relpath = request.path_params["relpath"]
        offset = int(request.query_params.get("offset") or 0)
        limit = int(request.query_params.get("limit") or 65536)
        return JSONResponse(
            {
                "ok": True,
                "data": manager.read_artifact(job_id, relpath, offset=offset, limit=limit),
            }
        )

    async def api_agents_run(request: Request) -> JSONResponse:
        body = await _parse_json_body(request)
        agent = str(body.get("agent") or "")
        prompt = str(body.get("prompt") or "")
        cwd = str(body.get("cwd") or "")
        if not cwd:
            raise RboxError(code="MISSING_FIELD", message="cwd is required.", http_status=400)
        res = await anyio.to_thread.run_sync(
            lambda: start_agent_job(
                manager,
                agent=agent,
                prompt=prompt,
                cwd=cwd,
                resume=body.get("resume"),
                model=body.get("model"),
                effort=body.get("effort"),
                disable_slash_commands=bool(body.get("disable_slash_commands", False)),
                exclusive=bool(body.get("exclusive", False)),
                lock_key=body.get("lock_key"),
                timeout_sec=body.get("timeout_sec"),
                wait_sec=float(body.get("wait_sec") or 0.0),
            )
        )
        return JSONResponse({"ok": True, "data": res}, status_code=201)

    async def handle_rbox_error(_request: Request, exc: RboxError) -> JSONResponse:
        return _error_response(exc)

    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/api/v1/health", api_health, methods=["GET"]),
        Route("/api/v1/sync", api_sync, methods=["POST"]),
        Route("/api/v1/jobs", api_jobs_create, methods=["POST"]),
        Route("/api/v1/jobs", api_jobs_list, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}", api_job_status, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}/logs", api_job_logs, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}/cancel", api_job_cancel, methods=["POST"]),
        Route("/api/v1/jobs/{job_id}/artifacts", api_artifacts_list, methods=["GET"]),
        Route("/api/v1/jobs/{job_id}/artifacts/{relpath:path}", api_artifact_read, methods=["GET"]),
        Route("/api/v1/agents/run", api_agents_run, methods=["POST"]),
        Mount("/", app=mcp_app),
    ]

    return Starlette(
        routes=routes,
        middleware=[Middleware(BearerAuthMiddleware, token=token)],
        exception_handlers={RboxError: handle_rbox_error},
        lifespan=lifespan,
    )


def acquire_server_lock(state_dir: Path) -> int:
    """Acquire exclusive non-blocking lock on <state_dir>/server.lock to prevent duplicate servers."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "server.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise RboxError(
            code="SERVER_ALREADY_RUNNING",
            message=f"Another rbox server already holds {lock_path}.",
            fix="Run `just status` or stop the existing server before starting a new one.",
            exit_code=EXIT_DOMAIN_FAILURE,
        ) from exc
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    return fd


def run_server(config: ServerConfig, *, host: str | None = None, port: int | None = None) -> None:
    """Start Uvicorn server after validating token and acquiring single-instance lock."""
    token = load_token(config.token_file)
    bind_host = host or config.host
    bind_port = port or config.port
    lock_fd = acquire_server_lock(config.state_dir)
    try:
        app = create_app(config, token)
        uvicorn.run(app, host=bind_host, port=bind_port, log_level="info")
    finally:
        os.close(lock_fd)
