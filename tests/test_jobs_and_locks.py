"""Tests for JobManager, LockManager, PGID termination, log/artifact paging, and security guards."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from remote_box.config import ServerConfig
from remote_box.errors import RboxError
from remote_box.jobs import JobManager


def _make_manager(tmp_path: Path) -> tuple[JobManager, Path]:
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"
    cfg = ServerConfig(
        state_dir=state_dir,
        token_file=tmp_path / "token",
        allowed_roots=[str(work_dir)],
    )
    return JobManager(cfg), work_dir


def test_async_job_and_log_paging_and_artifacts(tmp_path: Path) -> None:
    mgr, work_dir = _make_manager(tmp_path)
    script = (
        "import os; from pathlib import Path; "
        "print('LINE_1\\nLINE_2\\nLINE_3'); "
        "(Path(os.environ['RBOX_ARTIFACTS_DIR']) / 'summary.json').write_text('{\"tps\": 1234}')"
    )
    res = mgr.start_job(argv=[sys.executable, "-c", script], cwd=str(work_dir), wait_sec=10.0)
    assert res["status"] == "done"
    assert res["exit_code"] == 0
    job_id = res["job_id"]

    page1 = mgr.read_logs(job_id, stream="stdout", offset=0, limit=7)
    assert page1["chunk"] == "LINE_1\n"
    assert not page1["eof"]
    page2 = mgr.read_logs(job_id, stream="stdout", offset=page1["next_offset"], limit=64)
    assert "LINE_3" in page2["chunk"]
    assert page2["eof"]

    arts = mgr.list_artifacts(job_id)
    assert [a["path"] for a in arts["artifacts"]] == ["summary.json"]
    art = mgr.read_artifact(job_id, "summary.json")
    assert json.loads(art["content"]) == {"tps": 1234}

    with pytest.raises(RboxError) as exc_info:
        mgr.read_artifact(job_id, "../meta.json")
    assert exc_info.value.code == "PATH_FORBIDDEN"


def test_exclusive_and_keyed_locks(tmp_path: Path) -> None:
    mgr, work_dir = _make_manager(tmp_path)
    other_dir = work_dir / "other"
    other_dir.mkdir()

    j1 = mgr.start_job(argv=[sys.executable, "-c", "import time; time.sleep(30)"], cwd=str(work_dir))
    try:
        # Same cwd default lock_key collides
        with pytest.raises(RboxError) as exc_same:
            mgr.start_job(argv=[sys.executable, "-c", "print(1)"], cwd=str(work_dir))
        assert exc_same.value.code == "LOCK_BUSY"
        assert exc_same.value.http_status == 409

        # Exclusive fails while j1 is running
        with pytest.raises(RboxError) as exc_excl:
            mgr.start_job(argv=[sys.executable, "-c", "print(1)"], cwd=str(other_dir), exclusive=True)
        assert exc_excl.value.code == "LOCK_BUSY"

        # Different lock_key / cwd runs concurrently
        j2 = mgr.start_job(argv=[sys.executable, "-c", "print('ok')"], cwd=str(other_dir), wait_sec=5.0)
        assert j2["status"] == "done"
    finally:
        mgr.cancel_job(j1["job_id"])

    # Now exclusive lock succeeds and blocks others while active
    j3 = mgr.start_job(
        argv=[sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=str(work_dir),
        exclusive=True,
    )
    try:
        with pytest.raises(RboxError) as exc_blocked:
            mgr.start_job(argv=[sys.executable, "-c", "print(1)"], cwd=str(other_dir))
        assert exc_blocked.value.code == "LOCK_BUSY"
    finally:
        mgr.cancel_job(j3["job_id"])


def test_pgid_cancel_kills_grandchild(tmp_path: Path) -> None:
    mgr, work_dir = _make_manager(tmp_path)
    pid_file = work_dir / "child.pid"
    code = (
        "import subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
        "time.sleep(60)"
    )
    j = mgr.start_job(argv=[sys.executable, "-c", code], cwd=str(work_dir))
    deadline = time.monotonic() + 5.0
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid_file.exists()
    child_pid = int(pid_file.read_text())

    canceled = mgr.cancel_job(j["job_id"])
    assert canceled["status"] == "canceled"

    # Grandchild must also be dead
    time.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_forbidden_cwd_and_blocked_command(tmp_path: Path) -> None:
    mgr, work_dir = _make_manager(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(RboxError) as exc_cwd:
        mgr.start_job(argv=["echo", "hi"], cwd=str(outside))
    assert exc_cwd.value.code == "PATH_FORBIDDEN"

    with pytest.raises(RboxError) as exc_cmd:
        mgr.start_job(argv=["rm", "-rf", "/"], cwd=str(work_dir))
    assert exc_cmd.value.code == "COMMAND_BLOCKED"


def test_stale_running_job_reconciled_on_startup(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    state_dir = tmp_path / "state"
    stale_dir = state_dir / "jobs" / "20261210-000000-dead01"
    stale_dir.mkdir(parents=True)
    (stale_dir / "meta.json").write_text(
        json.dumps({"job_id": "20261210-000000-dead01", "status": "running", "pid": 999999}),
        encoding="utf-8",
    )
    cfg = ServerConfig(state_dir=state_dir, token_file=tmp_path / "token", allowed_roots=[str(work_dir)])
    mgr = JobManager(cfg)
    st = mgr.get_job_status("20261210-000000-dead01")
    assert st["status"] == "interrupted"
