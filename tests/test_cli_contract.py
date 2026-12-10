"""CLI contract tests: stream separation, --json envelopes, --plain, exit codes, NO_COLOR."""

from __future__ import annotations

import json
from pathlib import Path

from remote_box.cli import main
from remote_box.errors import EXIT_CONFIG_ERROR, EXIT_INVALID_USAGE, EXIT_RETRY_SAFE, EXIT_SUCCESS


def test_init_token_and_json_envelope(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    tok_path = tmp_path / "cfg" / "rbox" / "token"
    rc = main(["init-token", "--json", "--path", str(tok_path)])
    captured = capsys.readouterr()
    assert rc == EXIT_SUCCESS
    assert captured.err == ""
    data = json.loads(captured.out)
    assert data["ok"] is True
    assert data["data"]["created"] is True
    assert (tok_path.stat().st_mode & 0o777) == 0o600


def test_missing_target_or_token_exits_78_with_stderr_json(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty_cfg"))
    monkeypatch.delenv("RBOX_TOKEN", raising=False)
    monkeypatch.delenv("RBOX_URL", raising=False)
    rc = main(["health", "--json", "--target", "nonexistent"])
    captured = capsys.readouterr()
    assert rc == EXIT_CONFIG_ERROR
    assert captured.out == ""
    err = json.loads(captured.err.strip().splitlines()[-1])
    assert err["ok"] is False
    assert err["error"]["code"] == "TARGET_NOT_CONFIGURED"


def test_unreachable_remote_exits_75_retry_safe(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("RBOX_TOKEN", "dummy")
    # Unbound local port guarantees immediate ConnectError
    rc = main(["--url", "http://127.0.0.1:59999", "health", "--json"])
    captured = capsys.readouterr()
    assert rc == EXIT_RETRY_SAFE
    assert captured.out == ""
    err = json.loads(captured.err.strip().splitlines()[-1])
    assert err["ok"] is False
    assert err["error"]["code"] == "REMOTE_UNREACHABLE"
    assert err["error"]["transient"] is True


def test_missing_run_command_exits_2(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("RBOX_TOKEN", "dummy")
    rc = main(["--url", "http://127.0.0.1:59999", "run", "--json"])
    captured = capsys.readouterr()
    assert rc == EXIT_INVALID_USAGE
    assert captured.out == ""
    err = json.loads(captured.err.strip().splitlines()[-1])
    assert err["error"]["code"] == "MISSING_COMMAND"


def test_no_ansi_in_piped_human_or_plain_doctor(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    rc = main(["doctor", "--plain"])
    captured = capsys.readouterr()
    # In isolated empty XDG_CONFIG_HOME, server_token is missing -> doctor returns 1 with stderr explanation
    assert rc == 1
    assert "\033[" not in captured.out
    assert "\033[" not in captured.err
