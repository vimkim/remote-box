"""Tests for headless agent command building and JSON output parsing."""

from __future__ import annotations

import json

import pytest

from remote_box.agents import build_agent_command, parse_agent_output
from remote_box.errors import RboxError


def test_build_agent_commands() -> None:
    c = build_agent_command(agent="claude", prompt="hello", resume="sess-1", model="sonnet")
    assert c == [
        "claude",
        "-p",
        "hello",
        "--output-format",
        "json",
        "--dangerously-skip-permissions",
        "--resume",
        "sess-1",
        "--model",
        "sonnet",
    ]

    a = build_agent_command(
        agent="agy",
        prompt="hi",
        resume="conv-2",
        model="gemini-4",
        effort="high",
        disable_slash_commands=True,
    )
    assert a == [
        "agy",
        "-p",
        "hi",
        "--output-format",
        "json",
        "--dangerously-skip-permissions",
        "--resume",
        "conv-2",
        "--model",
        "gemini-4",
        "--effort",
        "high",
        "--disable-slash-commands",
    ]

    x = build_agent_command(agent="codex", prompt="do work", resume="thr-3", model="o4")
    assert x == ["codex", "exec", "resume", "thr-3", "do work", "--json", "-m", "o4"]

    with pytest.raises(RboxError):
        build_agent_command(agent="unknown", prompt="x")


def test_parse_claude_and_agy_real_schemas() -> None:
    claude_stdout = json.dumps(
        {
            "session_id": "e7afccf4-05ba-4007-a6c7-4bb882a675b4",
            "is_error": False,
            "subtype": "success",
            "result": "OK",
            "duration_ms": 892,
            "num_turns": 1,
            "total_cost_usd": 0.1632,
            "usage": {"input_tokens": 2, "output_tokens": 4},
        }
    )
    parsed_c = parse_agent_output(agent="claude", stdout_text=claude_stdout, stderr_text="", exit_code=0)
    assert parsed_c["session_id"] == "e7afccf4-05ba-4007-a6c7-4bb882a675b4"
    assert parsed_c["response"] == "OK"
    assert parsed_c["is_error"] is False
    assert parsed_c["cost_usd"] == pytest.approx(0.1632)

    agy_stdout = "Warning: noisy prefix\n" + json.dumps(
        {
            "conversation_id": "5b040eba-8c3d-4e39-80e1-236ce85b8544",
            "status": "SUCCESS",
            "response": "OK\n",
            "duration_seconds": 6.25,
            "num_turns": 1,
            "usage": {"total_tokens": 2429},
        }
    )
    parsed_a = parse_agent_output(agent="agy", stdout_text=agy_stdout, stderr_text="", exit_code=0)
    assert parsed_a["session_id"] == "5b040eba-8c3d-4e39-80e1-236ce85b8544"
    assert parsed_a["response"] == "OK\n"
    assert parsed_a["duration_ms"] == 6250
    assert parsed_a["is_error"] is False

    codex_stdout = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "thr-99"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}}),
            json.dumps({"type": "turn.completed", "usage": {"output_tokens": 12}}),
        ]
    )
    parsed_x = parse_agent_output(agent="codex", stdout_text=codex_stdout, stderr_text="", exit_code=0)
    assert parsed_x["session_id"] == "thr-99"
    assert parsed_x["response"] == "Done"
    assert parsed_x["is_error"] is False
