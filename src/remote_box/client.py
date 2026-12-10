"""HTTP client for talking to a remote remote-box daemon."""

from __future__ import annotations

from typing import Any

import httpx

from .errors import EXIT_DOMAIN_FAILURE, EXIT_RETRY_SAFE, RboxError


class RboxClient:
    """Thin synchronous REST client with retry-safe connection error mapping."""

    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self.base_url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        eff_timeout = timeout if timeout is not None else self.timeout
        url = f"{self.base_url}{path}"
        is_read_only = method.upper() == "GET"
        try:
            with httpx.Client(timeout=eff_timeout) as client:
                resp = client.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=json_body,
                    params=params,
                )
        except httpx.ConnectError as exc:
            raise RboxError(
                code="REMOTE_UNREACHABLE",
                message=f"Could not connect to {self.base_url}: {exc}",
                fix="Check Tailscale connectivity and verify `rboxd.service` is running on the target.",
                exit_code=EXIT_RETRY_SAFE,
                transient=True,
            ) from exc
        except httpx.TimeoutException as exc:
            # GET is safe to retry; mutating requests after dispatch are ambiguous.
            raise RboxError(
                code="REMOTE_TIMEOUT",
                message=f"Request {method} {path} timed out after {eff_timeout}s: {exc}",
                fix=(
                    "Retry the read or pass a larger wait timeout."
                    if is_read_only
                    else "Run `rbox job list` on the target before retrying to verify dispatch state."
                ),
                exit_code=EXIT_RETRY_SAFE if is_read_only else EXIT_DOMAIN_FAILURE,
                transient=is_read_only,
            ) from exc
        except httpx.HTTPError as exc:
            raise RboxError(
                code="HTTP_TRANSPORT_ERROR",
                message=f"Transport error calling {url}: {exc}",
                exit_code=EXIT_DOMAIN_FAILURE,
            ) from exc

        try:
            payload = resp.json()
        except ValueError as exc:
            raise RboxError(
                code="INVALID_REMOTE_RESPONSE",
                message=f"Remote returned HTTP {resp.status_code} with non-JSON body.",
                exit_code=EXIT_DOMAIN_FAILURE,
            ) from exc

        if resp.status_code >= 400 or not payload.get("ok"):
            err = payload.get("error") or {}
            raise RboxError(
                code=str(err.get("code") or f"HTTP_{resp.status_code}"),
                message=str(err.get("message") or f"Remote returned HTTP {resp.status_code}"),
                fix=str(err.get("fix") or ""),
                exit_code=EXIT_DOMAIN_FAILURE,
                http_status=resp.status_code,
                transient=bool(err.get("transient", False)),
                details=err.get("details") or {},
            )
        return payload.get("data") or {}

    def health(self) -> dict[str, Any]:
        return self.request("GET", "/api/v1/health")

    def sync(
        self,
        *,
        worktree_path: str,
        mode: str = "git",
        ref: str | None = None,
        patch_text: str | None = None,
        remote: str = "origin",
        clean: bool = False,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/api/v1/sync",
            json_body={
                "worktree_path": worktree_path,
                "mode": mode,
                "ref": ref,
                "patch_text": patch_text,
                "remote": remote,
                "clean": clean,
            },
            timeout=150.0,
        )

    def start_job(
        self,
        *,
        command: list[str],
        cwd: str,
        exclusive: bool = False,
        lock_key: str | None = None,
        timeout_sec: int | None = None,
        wait_sec: float = 0.0,
    ) -> dict[str, Any]:
        http_timeout = max(self.timeout, wait_sec + 15.0)
        return self.request(
            "POST",
            "/api/v1/jobs",
            json_body={
                "command": command,
                "cwd": cwd,
                "exclusive": exclusive,
                "lock_key": lock_key,
                "timeout_sec": timeout_sec,
                "wait_sec": wait_sec,
            },
            timeout=http_timeout,
        )

    def list_jobs(self, *, running_only: bool = False, limit: int = 30) -> dict[str, Any]:
        return self.request(
            "GET",
            "/api/v1/jobs",
            params={"running": "1" if running_only else "0", "limit": str(limit)},
        )

    def job_status(self, job_id: str, *, wait_sec: float = 0.0, tail: int = 30) -> dict[str, Any]:
        http_timeout = max(self.timeout, wait_sec + 15.0)
        return self.request(
            "GET",
            f"/api/v1/jobs/{job_id}",
            params={"wait": str(wait_sec), "tail": str(tail)},
            timeout=http_timeout,
        )

    def job_logs(
        self,
        job_id: str,
        *,
        stream: str = "stdout",
        offset: int = 0,
        limit: int = 16384,
    ) -> dict[str, Any]:
        return self.request(
            "GET",
            f"/api/v1/jobs/{job_id}/logs",
            params={"stream": stream, "offset": str(offset), "limit": str(limit)},
        )

    def job_cancel(self, job_id: str, *, stop_cubrid: bool = False) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/api/v1/jobs/{job_id}/cancel",
            json_body={"stop_cubrid": stop_cubrid},
            timeout=40.0,
        )

    def list_artifacts(self, job_id: str) -> dict[str, Any]:
        return self.request("GET", f"/api/v1/jobs/{job_id}/artifacts")

    def read_artifact(
        self,
        job_id: str,
        relpath: str,
        *,
        offset: int = 0,
        limit: int = 65536,
    ) -> dict[str, Any]:
        return self.request(
            "GET",
            f"/api/v1/jobs/{job_id}/artifacts/{relpath.lstrip('/')}",
            params={"offset": str(offset), "limit": str(limit)},
        )

    def agent_run(
        self,
        *,
        agent: str,
        prompt: str,
        cwd: str,
        resume: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        disable_slash_commands: bool = False,
        exclusive: bool = False,
        lock_key: str | None = None,
        timeout_sec: int | None = None,
        wait_sec: float = 0.0,
    ) -> dict[str, Any]:
        http_timeout = max(self.timeout, wait_sec + 15.0)
        return self.request(
            "POST",
            "/api/v1/agents/run",
            json_body={
                "agent": agent,
                "prompt": prompt,
                "cwd": cwd,
                "resume": resume,
                "model": model,
                "effort": effort,
                "disable_slash_commands": disable_slash_commands,
                "exclusive": exclusive,
                "lock_key": lock_key,
                "timeout_sec": timeout_sec,
                "wait_sec": wait_sec,
            },
            timeout=http_timeout,
        )
