"""Integration tests for REST /api/v1/* endpoints and /mcp Streamable HTTP."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from starlette.testclient import TestClient

from remote_box.config import ServerConfig
from remote_box.server import create_app


def _parse_mcp_response(resp) -> dict:
    ctype = resp.headers.get("content-type", "")
    if "application/json" in ctype:
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[len("data: ") :])
    raise AssertionError(f"Unparseable MCP response ({ctype}): {resp.text}")


def test_rest_and_mcp_endpoints(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    cfg = ServerConfig(
        state_dir=tmp_path / "state",
        token_file=tmp_path / "token",
        allowed_roots=[str(work_dir)],
    )
    token = "secret-test-token"
    app = create_app(cfg, token)
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app) as client:
        # /healthz is unauthenticated
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json()["ok"] is True

        # Protected endpoints reject missing/invalid tokens
        assert client.get("/api/v1/health").status_code == 401
        assert client.get("/api/v1/health", headers={"Authorization": "Bearer wrong"}).status_code == 401

        # Authenticated health
        hl = client.get("/api/v1/health", headers=headers)
        assert hl.status_code == 200
        assert hl.json()["data"]["cpus"] >= 1

        # Start and inspect job over REST
        jr = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={"command": [sys.executable, "-c", "print('REST_OK')"], "cwd": str(work_dir), "wait_sec": 10},
        )
        assert jr.status_code == 201
        job = jr.json()["data"]
        assert job["status"] == "done"
        assert "REST_OK" in job["stdout_tail"]

        logs = client.get(f"/api/v1/jobs/{job['job_id']}/logs", headers=headers)
        assert logs.status_code == 200
        assert "REST_OK" in logs.json()["data"]["chunk"]

        # MCP Streamable HTTP at /mcp (no 307 redirect, auth enforced)
        mcp_headers = {
            **headers,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        unauth_mcp = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert unauth_mcp.status_code == 401

        init_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "0.1"},
                },
            },
            follow_redirects=False,
        )
        assert init_resp.status_code == 200
        init_body = _parse_mcp_response(init_resp)
        assert init_body["result"]["serverInfo"]["name"] == "remote-box"

        tools_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert tools_resp.status_code == 200
        tool_names = {t["name"] for t in _parse_mcp_response(tools_resp)["result"]["tools"]}
        assert {"host_health", "job_start", "job_logs", "agent_run", "worktree_sync"} <= tool_names

        call_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "host_health", "arguments": {}},
            },
        )
        assert call_resp.status_code == 200
        call_payload = _parse_mcp_response(call_resp)
        text_content = call_payload["result"]["content"][0]["text"]
        assert "cpus" in json.loads(text_content)
