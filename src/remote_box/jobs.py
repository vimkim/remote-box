"""Async job execution, exclusive/keyed locking, PGID cleanup, and log/artifact paging."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import ServerConfig
from .errors import EXIT_DOMAIN_FAILURE, RboxError

MAX_LOG_READ_BYTES = 65536


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def tail_lines(path: Path, n: int = 30) -> list[str]:
    """Return the last N lines of a log file without loading huge files blindly."""
    if not path.is_file():
        return []
    size = path.stat().st_size
    read_size = min(size, 65536)
    with path.open("rb") as f:
        if size > read_size:
            f.seek(size - read_size)
        chunk = f.read(read_size).decode("utf-8", errors="replace")
    lines = chunk.splitlines()
    return lines[-n:] if n > 0 else []


class LockManager:
    """Thread-safe lock table supporting machine-wide exclusive locks and per-key locks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._exclusive_job_id: str | None = None
        self._keyed_jobs: dict[str, str] = {}
        self._running_jobs: set[str] = set()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "exclusive_job_id": self._exclusive_job_id,
                "running_jobs": sorted(self._running_jobs),
                "keyed_jobs": dict(self._keyed_jobs),
            }

    def acquire(self, job_id: str, *, exclusive: bool, lock_key: str | None) -> None:
        with self._lock:
            if self._exclusive_job_id is not None:
                raise RboxError(
                    code="LOCK_BUSY",
                    message=f"Machine is exclusively locked by job {self._exclusive_job_id}.",
                    fix=f"Wait for {self._exclusive_job_id} or cancel it with `rbox job cancel`.",
                    http_status=409,
                    details={"exclusive_job_id": self._exclusive_job_id},
                )
            if exclusive:
                if self._running_jobs:
                    running = sorted(self._running_jobs)
                    raise RboxError(
                        code="LOCK_BUSY",
                        message=f"Cannot acquire exclusive lock while jobs are running: {running}.",
                        fix="Wait for running jobs to complete or cancel them first.",
                        http_status=409,
                        details={"running_jobs": running},
                    )
                self._exclusive_job_id = job_id
                self._running_jobs.add(job_id)
                return

            if lock_key and lock_key in self._keyed_jobs:
                holder = self._keyed_jobs[lock_key]
                raise RboxError(
                    code="LOCK_BUSY",
                    message=f"Lock key {lock_key!r} is already held by job {holder}.",
                    fix=f"Wait for {holder} or pass a distinct --lock-key.",
                    http_status=409,
                    details={"lock_key": lock_key, "holder_job_id": holder},
                )
            if lock_key:
                self._keyed_jobs[lock_key] = job_id
            self._running_jobs.add(job_id)

    def release(self, job_id: str, *, lock_key: str | None) -> None:
        with self._lock:
            if self._exclusive_job_id == job_id:
                self._exclusive_job_id = None
            if lock_key and self._keyed_jobs.get(lock_key) == job_id:
                self._keyed_jobs.pop(lock_key, None)
            self._running_jobs.discard(job_id)


OnCompleteCallback = Callable[[Path, dict[str, Any]], dict[str, Any] | None]


class JobManager:
    """Manages async processes, PGID termination, logs, artifacts, and audit trail."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self.jobs_dir = config.state_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.audit_file = config.state_dir / "audit.jsonl"
        self.locks = LockManager()
        self._processes: dict[str, subprocess.Popen[bytes]] = {}
        self._events: dict[str, threading.Event] = {}
        self._cancel_flags: set[str] = set()
        self._meta_lock = threading.Lock()
        self._reconcile_stale_jobs()

    def _reconcile_stale_jobs(self) -> None:
        for job_dir in self.jobs_dir.iterdir():
            meta_path = job_dir / "meta.json"
            if not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if meta.get("status") == "running":
                pid = int(meta.get("pid") or 0)
                if not _is_pid_alive(pid):
                    meta["status"] = "interrupted"
                    meta["finished_at"] = _now_iso()
                    meta["error"] = "Daemon restarted or process exited unexpectedly."
                    _atomic_write_json(meta_path, meta)

    def _audit(self, event: str, payload: dict[str, Any]) -> None:
        record = {"ts": _now_iso(), "event": event, **payload}
        with self._meta_lock, self.audit_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def validate_cwd(self, cwd: str) -> Path:
        resolved = Path(cwd).expanduser().resolve()
        allowed = self.config.resolved_allowed_roots()
        if not any(resolved.is_relative_to(root) for root in allowed):
            raise RboxError(
                code="PATH_FORBIDDEN",
                message=f"Working directory {resolved} is outside allowed_roots.",
                fix=f"Use a directory under {[str(r) for r in allowed]} or update config.",
                http_status=403,
            )
        if not resolved.is_dir():
            raise RboxError(
                code="CWD_NOT_FOUND",
                message=f"Working directory does not exist: {resolved}",
                fix="Create or sync the worktree directory first.",
                http_status=400,
            )
        return resolved

    def validate_command(self, cmd_display: str) -> None:
        for pat in self.config.blocked_patterns:
            if re.search(pat, cmd_display):
                raise RboxError(
                    code="COMMAND_BLOCKED",
                    message=f"Command matched blocked safety pattern: {pat}",
                    fix="Run destructive host administration commands interactively via SSH.",
                    http_status=403,
                )

    def _job_dir(self, job_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", job_id):
            raise RboxError(code="INVALID_JOB_ID", message=f"Invalid job id: {job_id}", http_status=400)
        d = self.jobs_dir / job_id
        if not d.is_dir():
            raise RboxError(
                code="JOB_NOT_FOUND",
                message=f"Job not found: {job_id}",
                fix="Run `rbox job list` to inspect existing jobs.",
                http_status=404,
            )
        return d

    def _read_meta(self, job_id: str) -> dict[str, Any]:
        meta_path = self._job_dir(job_id) / "meta.json"
        if not meta_path.is_file():
            raise RboxError(code="JOB_NOT_FOUND", message=f"Missing metadata for {job_id}", http_status=404)
        return json.loads(meta_path.read_text(encoding="utf-8"))

    def start_job(
        self,
        *,
        argv: list[str],
        cwd: str,
        exclusive: bool = False,
        lock_key: str | None = None,
        timeout_sec: int | None = None,
        wait_sec: float = 0.0,
        kind: str = "command",
        extra_meta: dict[str, Any] | None = None,
        on_complete: OnCompleteCallback | None = None,
    ) -> dict[str, Any]:
        if not argv:
            raise RboxError(code="EMPTY_COMMAND", message="Command argv cannot be empty.", http_status=400)

        resolved_cwd = self.validate_cwd(cwd)
        cmd_display = " ".join(argv)
        self.validate_command(cmd_display)

        effective_lock_key = None if exclusive else (lock_key if lock_key is not None else str(resolved_cwd))
        job_id = f"{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        self.locks.acquire(job_id, exclusive=exclusive, lock_key=effective_lock_key)

        job_dir = self.jobs_dir / job_id
        artifacts_dir = job_dir / "artifacts"
        try:
            job_dir.mkdir(parents=True, exist_ok=True)
            artifacts_dir.mkdir(exist_ok=True)
            stdout_path = job_dir / "stdout.log"
            stderr_path = job_dir / "stderr.log"
            meta_path = job_dir / "meta.json"

            merged_env = os.environ.copy()
            merged_env["RBOX_JOB_ID"] = job_id
            merged_env["RBOX_ARTIFACTS_DIR"] = str(artifacts_dir)

            stdout_f = stdout_path.open("wb")
            stderr_f = stderr_path.open("wb")
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(resolved_cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_f,
                    stderr=stderr_f,
                    env=merged_env,
                    start_new_session=True,
                )
            finally:
                stdout_f.close()
                stderr_f.close()
        except Exception as exc:
            self.locks.release(job_id, lock_key=effective_lock_key)
            raise RboxError(
                code="JOB_SPAWN_FAILED",
                message=f"Failed to start process: {exc}",
                http_status=500,
            ) from exc

        eff_timeout = timeout_sec if timeout_sec is not None else self.config.default_timeout_sec
        done_event = threading.Event()
        meta: dict[str, Any] = {
            "job_id": job_id,
            "kind": kind,
            "argv": argv,
            "command": cmd_display,
            "cwd": str(resolved_cwd),
            "exclusive": exclusive,
            "lock_key": effective_lock_key,
            "timeout_sec": eff_timeout,
            "status": "running",
            "pid": proc.pid,
            "pgid": proc.pid,
            "exit_code": None,
            "started_at": _now_iso(),
            "finished_at": None,
            "duration_sec": None,
            **(extra_meta or {}),
        }
        with self._meta_lock:
            _atomic_write_json(meta_path, meta)
            self._processes[job_id] = proc
            self._events[job_id] = done_event

        self._audit("job_start", {"job_id": job_id, "kind": kind, "cwd": str(resolved_cwd), "command": cmd_display})

        monitor = threading.Thread(
            target=self._monitor_process,
            args=(job_id, proc, job_dir, effective_lock_key, eff_timeout, done_event, on_complete),
            daemon=True,
        )
        monitor.start()

        if wait_sec > 0:
            done_event.wait(timeout=wait_sec)
        return self.get_job_status(job_id)

    def _monitor_process(
        self,
        job_id: str,
        proc: subprocess.Popen[bytes],
        job_dir: Path,
        lock_key: str | None,
        timeout_sec: int,
        done_event: threading.Event,
        on_complete: OnCompleteCallback | None,
    ) -> None:
        t0 = time.monotonic()
        timed_out = False
        try:
            exit_code = proc.wait(timeout=timeout_sec if timeout_sec > 0 else None)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill_pgid(proc.pid)
            exit_code = proc.wait()
        duration = round(time.monotonic() - t0, 3)

        with self._meta_lock:
            meta_path = job_dir / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            canceled = job_id in self._cancel_flags
            self._cancel_flags.discard(job_id)
            if canceled:
                meta["status"] = "canceled"
            elif timed_out:
                meta["status"] = "timed_out"
            elif exit_code == 0:
                meta["status"] = "done"
            else:
                meta["status"] = "failed"
            meta["exit_code"] = exit_code
            meta["finished_at"] = _now_iso()
            meta["duration_sec"] = duration

            if on_complete is not None:
                try:
                    extra_result = on_complete(job_dir, meta)
                    if extra_result is not None:
                        _atomic_write_json(job_dir / "result.json", extra_result)
                        if extra_result.get("session_id"):
                            meta["session_id"] = extra_result["session_id"]
                        if extra_result.get("is_error") and meta["status"] == "done":
                            meta["status"] = "failed"
                except Exception as exc:
                    meta["postprocess_error"] = str(exc)

            _atomic_write_json(meta_path, meta)
            self._processes.pop(job_id, None)

        self.locks.release(job_id, lock_key=lock_key)
        self._audit("job_finish", {"job_id": job_id, "status": meta["status"], "exit_code": exit_code})
        done_event.set()

    @staticmethod
    def _kill_pgid(pgid: int, grace_sec: float = 5.0) -> None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + grace_sec
        while time.monotonic() < deadline:
            if not _is_pid_alive(pgid):
                return
            time.sleep(0.1)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGKILL)

    def wait_for_job(self, job_id: str, timeout_sec: float | None = None) -> dict[str, Any]:
        ev = self._events.get(job_id)
        if ev is not None and not ev.is_set():
            ev.wait(timeout=timeout_sec)
        return self.get_job_status(job_id)

    def get_job_status(self, job_id: str, tail: int = 30) -> dict[str, Any]:
        job_dir = self._job_dir(job_id)
        with self._meta_lock:
            meta = self._read_meta(job_id)
        result_path = job_dir / "result.json"
        result = None
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                result = None
        return {
            **meta,
            "stdout_tail": tail_lines(job_dir / "stdout.log", tail),
            "stderr_tail": tail_lines(job_dir / "stderr.log", tail),
            "result": result,
            "artifacts": self.list_artifacts(job_id)["artifacts"],
        }

    def list_jobs(self, *, running_only: bool = False, limit: int = 30) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        for job_dir in sorted(self.jobs_dir.iterdir(), reverse=True):
            meta_path = job_dir / "meta.json"
            if not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if running_only and meta.get("status") != "running":
                continue
            entries.append(meta)
            if len(entries) >= limit:
                break
        return {"jobs": entries, "locks": self.locks.snapshot()}

    def cancel_job(self, job_id: str, *, stop_cubrid: bool = False) -> dict[str, Any]:
        with self._meta_lock:
            meta = self._read_meta(job_id)
            if meta.get("status") == "running":
                self._cancel_flags.add(job_id)
                pgid = int(meta.get("pgid") or meta.get("pid") or 0)
            else:
                pgid = 0
        if pgid > 0:
            self._kill_pgid(pgid)
            ev = self._events.get(job_id)
            if ev is not None:
                ev.wait(timeout=6.0)
        cubrid_stopped = False
        if stop_cubrid and shutil.which("cubrid"):
            subprocess.run(["cubrid", "service", "stop"], capture_output=True, check=False, timeout=20)
            cubrid_stopped = True
        status = self.get_job_status(job_id)
        status["cubrid_service_stopped"] = cubrid_stopped
        return status

    def read_logs(
        self,
        job_id: str,
        *,
        stream: str = "stdout",
        offset: int = 0,
        limit: int = 16384,
    ) -> dict[str, Any]:
        if stream not in ("stdout", "stderr"):
            raise RboxError(code="INVALID_STREAM", message="stream must be 'stdout' or 'stderr'.", http_status=400)
        job_dir = self._job_dir(job_id)
        log_path = job_dir / f"{stream}.log"
        if not log_path.is_file():
            return {
                "job_id": job_id,
                "stream": stream,
                "chunk": "",
                "offset": 0,
                "next_offset": 0,
                "total_bytes": 0,
                "eof": True,
            }
        capped = max(1, min(int(limit), MAX_LOG_READ_BYTES))
        safe_offset = max(0, int(offset))
        total_bytes = log_path.stat().st_size
        with log_path.open("rb") as f:
            f.seek(safe_offset)
            data = f.read(capped)
        next_offset = safe_offset + len(data)
        return {
            "job_id": job_id,
            "stream": stream,
            "chunk": data.decode("utf-8", errors="replace"),
            "offset": safe_offset,
            "next_offset": next_offset,
            "total_bytes": total_bytes,
            "eof": next_offset >= total_bytes,
        }

    def list_artifacts(self, job_id: str) -> dict[str, Any]:
        artifacts_dir = (self._job_dir(job_id) / "artifacts").resolve()
        items: list[dict[str, Any]] = []
        if artifacts_dir.is_dir():
            for p in sorted(artifacts_dir.rglob("*")):
                if p.is_file():
                    items.append(
                        {
                            "path": str(p.relative_to(artifacts_dir)),
                            "bytes": p.stat().st_size,
                        }
                    )
        return {"job_id": job_id, "artifacts": items}

    def read_artifact(
        self,
        job_id: str,
        relpath: str,
        *,
        offset: int = 0,
        limit: int = MAX_LOG_READ_BYTES,
    ) -> dict[str, Any]:
        artifacts_dir = (self._job_dir(job_id) / "artifacts").resolve()
        target = (artifacts_dir / relpath).resolve()
        if not target.is_relative_to(artifacts_dir) or target == artifacts_dir:
            raise RboxError(
                code="PATH_FORBIDDEN",
                message=f"Artifact path escapes artifacts directory: {relpath}",
                http_status=403,
            )
        if not target.is_file():
            raise RboxError(
                code="ARTIFACT_NOT_FOUND",
                message=f"Artifact not found: {relpath}",
                http_status=404,
                exit_code=EXIT_DOMAIN_FAILURE,
            )
        capped = max(1, min(int(limit), MAX_LOG_READ_BYTES))
        safe_offset = max(0, int(offset))
        total_bytes = target.stat().st_size
        with target.open("rb") as f:
            f.seek(safe_offset)
            data = f.read(capped)
        next_offset = safe_offset + len(data)
        return {
            "job_id": job_id,
            "path": relpath,
            "content": data.decode("utf-8", errors="replace"),
            "offset": safe_offset,
            "next_offset": next_offset,
            "total_bytes": total_bytes,
            "eof": next_offset >= total_bytes,
        }

    def shutdown(self) -> None:
        """Stop monitoring; leave running background jobs alive or wait briefly."""
        pass
