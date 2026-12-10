"""Headless coding-agent command builder and JSON output parser (claude, agy, codex)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .errors import RboxError
from .jobs import JobManager

SUPPORTED_AGENTS = ("claude", "agy", "codex")


def build_agent_command(
    *,
    agent: str,
    prompt: str,
    resume: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    disable_slash_commands: bool = False,
) -> list[str]:
    """Build non-interactive headless command for claude, agy, or codex."""
    if agent not in SUPPORTED_AGENTS:
        raise RboxError(
            code="UNSUPPORTED_AGENT",
            message=f"Unsupported agent {agent!r}. Expected one of {SUPPORTED_AGENTS}.",
            fix="Use --agent claude, agy, or codex.",
            http_status=400,
        )
    if not prompt.strip():
        raise RboxError(code="EMPTY_PROMPT", message="Agent prompt cannot be empty.", http_status=400)

    if agent == "claude":
        cmd = ["claude", "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions"]
        if resume:
            cmd.extend(["--resume", resume])
        if model:
            cmd.extend(["--model", model])
        return cmd

    if agent == "agy":
        cmd = ["agy", "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions"]
        if resume:
            cmd.extend(["--resume", resume])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if disable_slash_commands:
            cmd.append("--disable-slash-commands")
        return cmd

    # codex
    if resume:
        cmd = ["codex", "exec", "resume", resume, prompt, "--json"]
    else:
        cmd = ["codex", "exec", "--json", "--dangerously-bypass-approvals-and-sandbox", prompt]
    if model:
        cmd.extend(["-m", model])
    return cmd


def _extract_json_objects(text: str) -> list[dict[str, Any]]:
    stripped = text.strip()
    if not stripped:
        return []
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return [parsed]
    except json.JSONDecodeError:
        pass

    objs: list[dict[str, Any]] = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                objs.append(item)
        except json.JSONDecodeError:
            continue
    return objs


def parse_agent_output(
    *,
    agent: str,
    stdout_text: str,
    stderr_text: str,
    exit_code: int,
) -> dict[str, Any]:
    """Normalize claude / agy / codex headless JSON output into one stable structure."""
    objs = _extract_json_objects(stdout_text)
    if not objs:
        return {
            "agent": agent,
            "session_id": None,
            "response": stdout_text.strip() or stderr_text.strip(),
            "is_error": exit_code != 0,
            "num_turns": None,
            "duration_ms": None,
            "usage": None,
            "cost_usd": None,
            "raw": None,
        }

    if agent == "claude":
        data = objs[-1]
        return {
            "agent": "claude",
            "session_id": data.get("session_id"),
            "response": data.get("result") or "",
            "is_error": bool(data.get("is_error")) or exit_code != 0,
            "num_turns": data.get("num_turns"),
            "duration_ms": data.get("duration_ms"),
            "usage": data.get("usage"),
            "cost_usd": data.get("total_cost_usd"),
            "raw": data,
        }

    if agent == "agy":
        data = objs[-1]
        status = str(data.get("status") or "").upper()
        dur_sec = data.get("duration_seconds")
        duration_ms = int(round(float(dur_sec) * 1000)) if dur_sec is not None else None
        return {
            "agent": "agy",
            "session_id": data.get("conversation_id"),
            "response": data.get("response") or "",
            "is_error": (status not in ("", "SUCCESS")) or exit_code != 0,
            "num_turns": data.get("num_turns"),
            "duration_ms": duration_ms,
            "usage": data.get("usage"),
            "cost_usd": None,
            "raw": data,
        }

    # codex NDJSON events
    session_id = None
    messages: list[str] = []
    usage = None
    for ev in objs:
        if ev.get("thread_id"):
            session_id = ev["thread_id"]
        elif ev.get("session_id"):
            session_id = ev["session_id"]
        if ev.get("type") == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                messages.append(str(item["text"]))
        if ev.get("type") == "turn.completed" and ev.get("usage"):
            usage = ev["usage"]
    return {
        "agent": "codex",
        "session_id": session_id,
        "response": "\n".join(messages) if messages else stdout_text.strip(),
        "is_error": exit_code != 0,
        "num_turns": None,
        "duration_ms": None,
        "usage": usage,
        "cost_usd": None,
        "raw": objs[-1],
    }


def start_agent_job(
    manager: JobManager,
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
    """Launch claude / agy / codex as an async job and normalize JSON result upon completion."""
    argv = build_agent_command(
        agent=agent,
        prompt=prompt,
        resume=resume,
        model=model,
        effort=effort,
        disable_slash_commands=disable_slash_commands,
    )

    def _on_complete(job_dir: Path, meta: dict[str, Any]) -> dict[str, Any]:
        stdout_text = (job_dir / "stdout.log").read_text(encoding="utf-8", errors="replace")
        stderr_text = (job_dir / "stderr.log").read_text(encoding="utf-8", errors="replace")
        return parse_agent_output(
            agent=agent,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            exit_code=int(meta.get("exit_code") or 0),
        )

    return manager.start_job(
        argv=argv,
        cwd=cwd,
        exclusive=exclusive,
        lock_key=lock_key if lock_key is not None else "",
        timeout_sec=timeout_sec,
        wait_sec=wait_sec,
        kind=f"agent:{agent}",
        extra_meta={"agent": agent, "resume": resume, "model": model},
        on_complete=_on_complete,
    )
