"""CLI entrypoint for `rbox` (Unix stream separation, --json/--plain, semantic exit codes)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .client import RboxClient
from .config import (
    AppConfig,
    ensure_token,
    load_config,
    load_token,
    resolve_target,
)
from .errors import (
    EXIT_DOMAIN_FAILURE,
    EXIT_INVALID_USAGE,
    EXIT_SIGINT,
    EXIT_SUCCESS,
    RboxError,
)
from .host import collect_host_health
from .server import run_server
from .sync import build_local_patch, sync_via_rsync


def _resolve_output_mode(args: argparse.Namespace) -> tuple[str, bool, bool]:
    """Resolve output mode ('json'|'plain'|'human'), use_color, quiet."""
    is_json = bool(getattr(args, "json", False))
    is_plain = bool(getattr(args, "plain", False))
    no_color_flag = bool(getattr(args, "no_color", False))
    quiet = bool(getattr(args, "quiet", False))

    if is_json:
        return "json", False, quiet
    if is_plain:
        return "plain", False, quiet

    force_color = os.environ.get("FORCE_COLOR")
    if no_color_flag:
        use_color = False
    elif force_color is not None:
        use_color = force_color in ("", "1", "2", "3", "true")
    elif os.environ.get("NO_COLOR") or "NODE_DISABLE_COLORS" in os.environ or os.environ.get("TERM") == "dumb":
        use_color = False
    else:
        use_color = sys.stdout.isatty()

    mode = "human" if sys.stdout.isatty() else "plain"
    return mode, use_color, quiet


def _c(text: str, code: str, use_color: bool) -> str:
    if not use_color:
        return text
    return f"\033[{code}m{text}\033[0m"


def _emit_success(data: Any, mode: str, use_color: bool, quiet: bool, command: str) -> None:
    if mode == "json":
        sys.stdout.write(json.dumps({"ok": True, "data": data}, ensure_ascii=False) + "\n")
        return
    if quiet:
        return
    if mode == "plain":
        _render_plain(command, data)
    else:
        _render_human(command, data, use_color)


def _emit_error(err: RboxError, mode: str) -> None:
    if mode == "json":
        sys.stderr.write(json.dumps({"ok": False, "error": err.to_dict()}, ensure_ascii=False) + "\n")
        return
    if err.code == "DOCTOR_FAILED" and isinstance(err.details, dict) and err.details.get("checks"):
        for chk in err.details["checks"]:
            tag = "PASS" if chk["ok"] else ("WARN" if not chk.get("required", True) else "FAIL")
            sys.stderr.write(f"  [{tag}] {chk['name']}: {chk['detail']}\n")
            if not chk["ok"] and chk.get("fix"):
                sys.stderr.write(f"         fix: {chk['fix']}\n")
    sys.stderr.write(f"Error: {err.code} — {err.message}\n")
    if err.fix:
        sys.stderr.write(f"Fix: {err.fix}\n")


def _render_plain(command: str, data: Any) -> None:
    if command == "job list":
        for j in data.get("jobs", []):
            sys.stdout.write(
                "\t".join(
                    [
                        str(j.get("job_id", "")),
                        str(j.get("status", "")),
                        str(j.get("exit_code", "")),
                        str(j.get("cwd", "")),
                        str(j.get("command", "")),
                    ]
                )
                + "\n"
            )
        return
    if command == "artifact list":
        for a in data.get("artifacts", []):
            sys.stdout.write(f"{a.get('path', '')}\t{a.get('bytes', 0)}\n")
        return
    if command == "job logs":
        sys.stdout.write(data.get("chunk", ""))
        return
    if command == "artifact get":
        sys.stdout.write(data.get("content", ""))
        return
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (dict, list)):
                sys.stdout.write(f"{k}\t{json.dumps(v, ensure_ascii=False)}\n")
            else:
                sys.stdout.write(f"{k}\t{v}\n")


def _render_human(command: str, data: Any, use_color: bool) -> None:
    if command == "health":
        ready = data.get("benchmark_ready")
        badge = _c("READY", "32", use_color) if ready else _c("WARN", "33", use_color)
        la = data.get("loadavg", {})
        mem = data.get("memory", {})
        sys.stdout.write(
            f"{data.get('hostname')} ({data.get('os')}) — benchmark {badge}\n"
            f"CPUs: {data.get('cpus')}  Governor: {data.get('scaling_governor')}  "
            f"Load: {la.get('1m')}/{la.get('5m')}/{la.get('15m')}  "
            f"MemFree: {mem.get('available_mb')}/{mem.get('total_mb')} MB\n"
            f"perf_paranoid: {data.get('perf_event_paranoid')}  "
            f"perf: {data.get('tools', {}).get('perf') or 'MISSING'}  "
            f"cub_procs: {len(data.get('cubrid_processes', []))}\n"
        )
        for w in data.get("warnings", []):
            sys.stdout.write(_c(f"  [warn] {w['code']}: {w['message']} (fix: {w['fix']})\n", "33", use_color))
        return

    if command in ("run", "job status", "job cancel", "ask"):
        st = data.get("status", "")
        color = "32" if st == "done" else ("36" if st == "running" else "31")
        sys.stdout.write(
            f"job={data.get('job_id')} status={_c(st, color, use_color)} "
            f"exit={data.get('exit_code')} duration={data.get('duration_sec')}s\n"
        )
        if data.get("result") and data["result"].get("session_id"):
            sys.stdout.write(f"session_id={data['result']['session_id']}\n")
        if data.get("result") and data["result"].get("response"):
            sys.stdout.write("\n" + str(data["result"]["response"]).rstrip() + "\n")
        else:
            for line in data.get("stdout_tail", []):
                sys.stdout.write(line + "\n")
            if data.get("stderr_tail"):
                sys.stdout.write("--- stderr tail ---\n")
                for line in data["stderr_tail"]:
                    sys.stdout.write(line + "\n")
        return

    if command == "job list":
        for j in data.get("jobs", []):
            sys.stdout.write(
                f"{j.get('job_id')}  {j.get('status'):10s}  exit={str(j.get('exit_code')):4s}  {j.get('command')}\n"
            )
        return

    if command == "job logs":
        sys.stdout.write(data.get("chunk", ""))
        return

    if command == "artifact list":
        for a in data.get("artifacts", []):
            sys.stdout.write(f"{a.get('bytes', 0):10d}  {a.get('path')}\n")
        return

    if command == "artifact get":
        if not data.get("saved_to"):
            sys.stdout.write(data.get("content", ""))
        else:
            sys.stdout.write(f"Saved {data.get('path')} -> {data.get('saved_to')}\n")
        return

    if command == "doctor":
        ok = data.get("ok")
        sys.stdout.write(f"rbox doctor: {_c('OK' if ok else 'FAILED', '32' if ok else '31', use_color)}\n")
        for chk in data.get("checks", []):
            label = (
                _c("PASS", "32", use_color)
                if chk["ok"]
                else (_c("WARN", "33", use_color) if not chk.get("required", True) else _c("FAIL", "31", use_color))
            )
            sys.stdout.write(f"  [{label}] {chk['name']}: {chk['detail']}\n")
            if not chk["ok"] and chk.get("fix"):
                sys.stdout.write(f"         fix: {chk['fix']}\n")
        return

    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _make_client(config: AppConfig, args: argparse.Namespace) -> tuple[RboxClient, Any]:
    target = resolve_target(
        config,
        target_name=getattr(args, "target", None),
        url_override=getattr(args, "url", None),
    )
    token = load_token(target.token_file)
    return RboxClient(target.url, token, timeout=config.client.timeout_sec), target


def _run_doctor(config: AppConfig) -> tuple[dict[str, Any], bool]:
    health = collect_host_health()
    checks: list[dict[str, Any]] = []

    req_tools = ("uv", "python3", "git", "just", "claude", "agy")
    for t in req_tools:
        path = health["tools"].get(t)
        checks.append(
            {
                "name": f"tool:{t}",
                "ok": path is not None,
                "required": True,
                "detail": path or "missing from PATH",
                "fix": f"Install `{t}` and ensure it is on PATH.",
            }
        )

    tok_exists = config.server.token_file.expanduser().is_file()
    checks.append(
        {
            "name": "server_token",
            "ok": tok_exists,
            "required": True,
            "detail": str(config.server.token_file.expanduser()),
            "fix": "Run `rbox init-token` (or `just setup`).",
        }
    )

    unit_path = Path.home() / ".config" / "systemd" / "user" / "rboxd.service"
    checks.append(
        {
            "name": "systemd_unit",
            "ok": unit_path.is_file(),
            "required": False,
            "detail": str(unit_path) if unit_path.is_file() else "not installed",
            "fix": "Run `just setup`.",
        }
    )
    linger = health.get("linger")
    checks.append(
        {
            "name": "systemd_linger",
            "ok": linger == "yes",
            "required": False,
            "detail": f"Linger={linger}",
            "fix": f"loginctl enable-linger {os.environ.get('USER', '$USER')}",
        }
    )

    for w in health.get("warnings", []):
        checks.append(
            {
                "name": w["code"].lower(),
                "ok": False,
                "required": False,
                "detail": w["message"],
                "fix": w["fix"],
            }
        )

    if not health.get("warnings"):
        checks.append(
            {
                "name": "benchmark_readiness",
                "ok": True,
                "required": False,
                "detail": "governor=performance, perf ready, no active cub_*",
                "fix": "",
            }
        )

    required_ok = all(c["ok"] for c in checks if c["required"])
    return {"ok": required_ok, "checks": checks, "host": health}, required_ok


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--target", default=argparse.SUPPRESS, help="Target machine name from config.toml")
    common.add_argument("--url", default=argparse.SUPPRESS, help="Override remote server URL")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit structured JSON envelope")
    common.add_argument("--plain", action="store_true", default=argparse.SUPPRESS, help="Emit grep-friendly TSV rows")
    common.add_argument("--no-color", action="store_true", default=argparse.SUPPRESS, help="Disable ANSI color")
    common.add_argument(
        "-q", "--quiet", action="store_true", default=argparse.SUPPRESS, help="Suppress stdout on success"
    )

    epilog = (
        "Examples:\n"
        "  rbox health --json\n"
        "  rbox run --cwd ~/gh/cb/develop --exclusive --wait 120 -- just build-and-install\n"
        "  rbox ask --agent claude --cwd ~/gh/cb/develop --wait 60 'Summarize build failures'\n"
        "  rbox sync ~/gh/cb/CBRD-1234 --mode patch\n\n"
        "Exit codes:\n"
        "  0   Success\n"
        "  1   Domain or remote job failure\n"
        "  2   Invalid CLI usage\n"
        "  75  Temporary pre-dispatch connectivity failure (retry-safe)\n"
        "  78  Configuration or token error\n"
        "  130 Interrupted (SIGINT)\n"
    )
    parser = argparse.ArgumentParser(
        prog="rbox",
        parents=[common],
        description="Control a remote Linux build/benchmark desktop and its coding agents over Tailscale.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"rbox {__version__}")

    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND")

    sub.add_parser("health", parents=[common], help="Inspect remote host health, governor, perf, and locks")

    p_sync = sub.add_parser("sync", parents=[common], help="Sync code to a remote worktree (git, patch, or rsync)")
    p_sync.add_argument("worktree", help="Remote worktree path (or local worktree basename under ~/gh/cb)")
    p_sync.add_argument("--mode", choices=("git", "patch", "rsync"), default="git")
    p_sync.add_argument("--ref", default=None, help="Branch, tag, or commit to checkout")
    p_sync.add_argument("--remote", default="origin", help="Git remote for mode=git")
    p_sync.add_argument("--local-dir", default=".", help="Local directory for mode=patch or mode=rsync")
    p_sync.add_argument("--clean", action="store_true", help="Reset dirty remote worktree before syncing")
    p_sync.add_argument("-n", "--dry-run", action="store_true", help="Preview rsync transfer without changing files")

    p_run = sub.add_parser("run", parents=[common], help="Run a build, test, or benchmark job remotely")
    p_run.add_argument("--cwd", default=None, help="Remote working directory")
    p_run.add_argument("--exclusive", action="store_true", help="Acquire exclusive machine-wide benchmark lock")
    p_run.add_argument("--lock-key", default=None, help="Custom concurrency lock key (defaults to cwd)")
    p_run.add_argument("--timeout", type=int, default=None, help="Max job runtime in seconds")
    p_run.add_argument("--wait", type=float, default=0.0, help="Wait up to N seconds for completion")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="Command to execute (prefix with --)")

    p_job = sub.add_parser("job", parents=[common], help="Inspect, tail, or cancel remote jobs")
    job_sub = p_job.add_subparsers(dest="job_cmd", metavar="SUBCOMMAND")

    p_jlist = job_sub.add_parser("list", parents=[common], help="List recent or running jobs")
    p_jlist.add_argument("--running", action="store_true", help="Show only running jobs")
    p_jlist.add_argument("--limit", type=int, default=30)

    p_jstat = job_sub.add_parser("status", parents=[common], help="Get job status and output tail")
    p_jstat.add_argument("job_id")
    p_jstat.add_argument("--wait", type=float, default=0.0, help="Wait up to N seconds for completion")
    p_jstat.add_argument("--tail", type=int, default=30)

    p_jlogs = job_sub.add_parser("logs", parents=[common], help="Read paged job logs")
    p_jlogs.add_argument("job_id")
    p_jlogs.add_argument("--stream", choices=("stdout", "stderr"), default="stdout")
    p_jlogs.add_argument("--offset", type=int, default=0)
    p_jlogs.add_argument("--limit", type=int, default=16384)

    p_jcancel = job_sub.add_parser("cancel", parents=[common], help="Cancel a running job (PGID kill)")
    p_jcancel.add_argument("job_id")
    p_jcancel.add_argument("--stop-cubrid", action="store_true", help="Also run `cubrid service stop`")

    p_art = sub.add_parser("artifact", parents=[common], help="List or fetch job artifacts")
    art_sub = p_art.add_subparsers(dest="art_cmd", metavar="SUBCOMMAND")

    p_alist = art_sub.add_parser("list", parents=[common], help="List job artifacts")
    p_alist.add_argument("job_id")

    p_aget = art_sub.add_parser("get", parents=[common], help="Read or download an artifact")
    p_aget.add_argument("job_id")
    p_aget.add_argument("relpath")
    p_aget.add_argument("--offset", type=int, default=0)
    p_aget.add_argument("--limit", type=int, default=65536)
    p_aget.add_argument("-o", "--output", default=None, help="Write artifact content to local file")

    p_ask = sub.add_parser("ask", parents=[common], help="Run claude, agy, or codex headlessly on the remote box")
    p_ask.add_argument("--agent", choices=("claude", "agy", "codex"), default="claude")
    p_ask.add_argument("--cwd", default=None, help="Remote working directory")
    p_ask.add_argument("--resume", default=None, help="Session/conversation ID to resume")
    p_ask.add_argument("--model", default=None)
    p_ask.add_argument("--effort", default=None)
    p_ask.add_argument("--disable-slash-commands", action="store_true")
    p_ask.add_argument("--exclusive", action="store_true", help="Hold machine-wide exclusive lock")
    p_ask.add_argument("--timeout", type=int, default=None)
    p_ask.add_argument("--wait", type=float, default=0.0, help="Wait up to N seconds for completion")
    p_ask.add_argument("prompt", help="Prompt text for the remote agent")

    p_serve = sub.add_parser("serve", parents=[common], help="Run remote-box daemon (HTTP API + /mcp)")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)

    p_tok = sub.add_parser("init-token", parents=[common], help="Create 0600 bearer token if missing")
    p_tok.add_argument("--path", default=None, help="Override token file path")

    sub.add_parser("doctor", parents=[common], help="Check local/daemon prerequisites and benchmark readiness")

    return parser


def _dispatch(args: argparse.Namespace, config: AppConfig) -> tuple[str, Any, int]:
    cmd = args.cmd
    if cmd == "init-token":
        tok_path = Path(args.path).expanduser() if args.path else config.server.token_file
        path, created = ensure_token(tok_path)
        return "init-token", {"path": str(path), "created": created}, EXIT_SUCCESS

    if cmd == "doctor":
        data, ok = _run_doctor(config)
        if not ok:
            raise RboxError(
                code="DOCTOR_FAILED",
                message="One or more required prerequisites failed.",
                fix="Inspect the failed checks and re-run `rbox doctor`.",
                exit_code=EXIT_DOMAIN_FAILURE,
                details=data,
            )
        return "doctor", data, EXIT_SUCCESS

    if cmd == "serve":
        run_server(config.server, host=args.host, port=args.port)
        return "serve", {"stopped": True}, EXIT_SUCCESS

    client, target = _make_client(config, args)

    if cmd == "health":
        return "health", client.health(), EXIT_SUCCESS

    if cmd == "sync":
        local_dir = Path(args.local_dir).expanduser().resolve()
        if args.mode == "rsync":
            if not target.ssh_host:
                raise RboxError(
                    code="SSH_HOST_MISSING",
                    message=f"Target {target.name!r} has no ssh_host for rsync.",
                    exit_code=EXIT_INVALID_USAGE,
                )
            res = sync_via_rsync(local_dir, ssh_host=target.ssh_host, remote_dir=args.worktree, dry_run=args.dry_run)
            return "sync", res, EXIT_SUCCESS
        patch_text = build_local_patch(local_dir) if args.mode == "patch" else None
        if args.dry_run:
            return (
                "sync",
                {
                    "dry_run": True,
                    "mode": args.mode,
                    "worktree": args.worktree,
                    "ref": args.ref,
                    "patch_bytes": len(patch_text.encode("utf-8")) if patch_text else 0,
                },
                EXIT_SUCCESS,
            )
        res = client.sync(
            worktree_path=args.worktree,
            mode=args.mode,
            ref=args.ref,
            patch_text=patch_text,
            remote=args.remote,
            clean=args.clean,
        )
        return "sync", res, EXIT_SUCCESS

    if cmd == "run":
        argv = list(args.command or [])
        if argv and argv[0] == "--":
            argv = argv[1:]
        if not argv:
            raise RboxError(
                code="MISSING_COMMAND",
                message="No command provided to `rbox run`.",
                fix="Usage: rbox run --cwd /path -- <command...>",
                exit_code=EXIT_INVALID_USAGE,
            )
        cwd = args.cwd or target.default_cwd
        data = client.start_job(
            command=argv,
            cwd=cwd,
            exclusive=args.exclusive,
            lock_key=args.lock_key,
            timeout_sec=args.timeout,
            wait_sec=args.wait,
        )
        if args.wait > 0 and data.get("status") in ("failed", "timed_out", "canceled", "interrupted"):
            st_name = data.get("status")
            ec = data.get("exit_code")
            raise RboxError(
                code="JOB_FAILED",
                message=f"Job {data.get('job_id')} ended with status={st_name} (exit={ec}).",
                fix=f"Inspect logs via `rbox job logs {data.get('job_id')}`.",
                exit_code=EXIT_DOMAIN_FAILURE,
                details=data,
            )
        return "run", data, EXIT_SUCCESS

    if cmd == "job":
        subcmd = args.job_cmd
        if subcmd == "list":
            return "job list", client.list_jobs(running_only=args.running, limit=args.limit), EXIT_SUCCESS
        if subcmd == "status":
            data = client.job_status(args.job_id, wait_sec=args.wait, tail=args.tail)
            return "job status", data, EXIT_SUCCESS
        if subcmd == "logs":
            data = client.job_logs(args.job_id, stream=args.stream, offset=args.offset, limit=args.limit)
            return "job logs", data, EXIT_SUCCESS
        if subcmd == "cancel":
            data = client.job_cancel(args.job_id, stop_cubrid=args.stop_cubrid)
            return "job cancel", data, EXIT_SUCCESS
        raise RboxError(code="INVALID_USAGE", message="Missing job subcommand.", exit_code=EXIT_INVALID_USAGE)

    if cmd == "artifact":
        subcmd = args.art_cmd
        if subcmd == "list":
            return "artifact list", client.list_artifacts(args.job_id), EXIT_SUCCESS
        if subcmd == "get":
            data = client.read_artifact(args.job_id, args.relpath, offset=args.offset, limit=args.limit)
            if args.output:
                out_path = Path(args.output).expanduser()
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(data.get("content", ""), encoding="utf-8")
                data["saved_to"] = str(out_path)
            return "artifact get", data, EXIT_SUCCESS
        raise RboxError(code="INVALID_USAGE", message="Missing artifact subcommand.", exit_code=EXIT_INVALID_USAGE)

    if cmd == "ask":
        cwd = args.cwd or target.default_cwd
        data = client.agent_run(
            agent=args.agent,
            prompt=args.prompt,
            cwd=cwd,
            resume=args.resume,
            model=args.model,
            effort=args.effort,
            disable_slash_commands=args.disable_slash_commands,
            exclusive=args.exclusive,
            timeout_sec=args.timeout,
            wait_sec=args.wait,
        )
        if args.wait > 0 and data.get("status") in ("failed", "timed_out", "canceled", "interrupted"):
            raise RboxError(
                code="AGENT_FAILED",
                message=f"Agent job {data.get('job_id')} ended with status={data.get('status')}.",
                fix=f"Inspect logs via `rbox job logs {data.get('job_id')}`.",
                exit_code=EXIT_DOMAIN_FAILURE,
                details=data,
            )
        return "ask", data, EXIT_SUCCESS

    raise RboxError(code="INVALID_USAGE", message=f"Unknown command: {cmd}", exit_code=EXIT_INVALID_USAGE)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_INVALID_USAGE

    if not args.cmd:
        parser.print_help(sys.stderr)
        return EXIT_INVALID_USAGE

    mode, use_color, quiet = _resolve_output_mode(args)
    try:
        config = load_config()
        command_name, data, code = _dispatch(args, config)
        _emit_success(data, mode, use_color, quiet, command_name)
        return code
    except RboxError as exc:
        _emit_error(exc, mode)
        return exc.exit_code
    except KeyboardInterrupt:
        _emit_error(RboxError(code="INTERRUPTED", message="Interrupted by user.", exit_code=EXIT_SIGINT), mode)
        return EXIT_SIGINT


if __name__ == "__main__":
    raise SystemExit(main())
