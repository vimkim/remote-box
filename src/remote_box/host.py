"""Host health, benchmark readiness, and CUBRID runtime inspection."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

PROBE_TOOLS = (
    "uv",
    "python3",
    "just",
    "ccache",
    "ninja",
    "cmake",
    "git",
    "tailscale",
    "perf",
    "claude",
    "agy",
    "codex",
    "herdr",
    "cubrid",
)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _read_os_pretty_name() -> str:
    text = _read_text(Path("/etc/os-release")) or ""
    for line in text.splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return os.uname().sysname


def _read_memory_mb() -> dict[str, int]:
    text = _read_text(Path("/proc/meminfo")) or ""
    info: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            key = parts[0][:-1]
            if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                with contextlib.suppress(ValueError):
                    info[key] = int(parts[1]) // 1024
    return {
        "total_mb": info.get("MemTotal", 0),
        "available_mb": info.get("MemAvailable", 0),
        "swap_total_mb": info.get("SwapTotal", 0),
        "swap_free_mb": info.get("SwapFree", 0),
    }


def _read_disk_gb(path: Path) -> dict[str, float]:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return {"total_gb": 0.0, "free_gb": 0.0}
    gb = 1024**3
    return {
        "total_gb": round(usage.total / gb, 1),
        "free_gb": round(usage.free / gb, 1),
    }


def _read_governor() -> str | None:
    return _read_text(Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"))


def _read_int_sysctl(path: Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _find_cubrid_processes() -> list[dict[str, Any]]:
    procs: list[dict[str, Any]] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return procs
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        comm = _read_text(entry / "comm") or ""
        if comm.startswith("cub_") or comm == "cubrid":
            try:
                cmdline_raw = (entry / "cmdline").read_bytes()
                cmdline = cmdline_raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            except OSError:
                cmdline = comm
            procs.append({"pid": int(entry.name), "comm": comm, "cmdline": cmdline})
    return procs


def _read_linger(user: str) -> str | None:
    if not shutil.which("loginctl"):
        return None
    try:
        res = subprocess.run(
            ["loginctl", "show-user", user, "-p", "Linger", "--value"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except OSError:
        pass
    return None


def collect_host_health(lock_state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Collect host metrics, installed tools, CUBRID processes, and benchmark readiness."""
    load1, load5, load15 = os.getloadavg()
    cpus = os.cpu_count() or 1
    governor = _read_governor()
    paranoid = _read_int_sysctl(Path("/proc/sys/kernel/perf_event_paranoid"))
    kptr = _read_int_sysctl(Path("/proc/sys/kernel/kptr_restrict"))
    tools = {name: shutil.which(name) for name in PROBE_TOOLS}
    cubrid_procs = _find_cubrid_processes()

    warnings: list[dict[str, str]] = []
    if governor is not None and governor != "performance":
        warnings.append(
            {
                "code": "GOVERNOR_NOT_PERFORMANCE",
                "message": f"CPU scaling governor is '{governor}' instead of 'performance'.",
                "fix": "sudo cpupower frequency-set -g performance",
            }
        )
    if tools.get("perf") is None:
        warnings.append(
            {
                "code": "PERF_MISSING",
                "message": "`perf` binary is not installed.",
                "fix": "sudo dnf install -y perf",
            }
        )
    if paranoid is not None and paranoid > 0:
        warnings.append(
            {
                "code": "PERF_PARANOID_RESTRICTED",
                "message": f"kernel.perf_event_paranoid is {paranoid} (blocks unprivileged perf).",
                "fix": "sudo sysctl -w kernel.perf_event_paranoid=-1",
            }
        )
    if cubrid_procs:
        warnings.append(
            {
                "code": "CUBRID_PROCS_ACTIVE",
                "message": f"{len(cubrid_procs)} active CUBRID process(es) detected.",
                "fix": "Stop idle CUBRID processes before exclusive benchmarks.",
            }
        )
    if load1 > max(2.0, cpus * 0.25):
        warnings.append(
            {
                "code": "HIGH_LOADAVG",
                "message": f"1m load average is {load1:.2f} across {cpus} CPUs.",
                "fix": "Wait for background activity to settle before benchmarking.",
            }
        )

    benchmark_ready = not any(
        w["code"]
        in (
            "GOVERNOR_NOT_PERFORMANCE",
            "PERF_MISSING",
            "PERF_PARANOID_RESTRICTED",
            "CUBRID_PROCS_ACTIVE",
        )
        for w in warnings
    )

    user = os.environ.get("USER") or ""
    return {
        "hostname": socket.gethostname(),
        "os": _read_os_pretty_name(),
        "cpus": cpus,
        "loadavg": {"1m": round(load1, 2), "5m": round(load5, 2), "15m": round(load15, 2)},
        "memory": _read_memory_mb(),
        "disk": {
            "home": _read_disk_gb(Path.home()),
            "tmp": _read_disk_gb(Path("/tmp")),
        },
        "scaling_governor": governor,
        "perf_event_paranoid": paranoid,
        "kptr_restrict": kptr,
        "linger": _read_linger(user) if user else None,
        "tools": tools,
        "cubrid_processes": cubrid_procs,
        "locks": lock_state or {"exclusive_job_id": None, "running_jobs": [], "keyed_jobs": {}},
        "warnings": warnings,
        "benchmark_ready": benchmark_ready,
    }
