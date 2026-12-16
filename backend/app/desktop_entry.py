"""Unified CLI and PyInstaller sidecar entrypoint for OpenReview Tracker."""
import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import threading
import time
import webbrowser

from .platform_compat import default_data_dir
from .version import APP_VERSION

READY_PREFIX = "OPENREVIEW_MONITOR_READY "
SUPPORTED_SUBCOMMANDS = ("worker", "check-paper", "probe-paper", "probe-schedule")


def _app_version() -> str:
    return APP_VERSION


def dispatch_subcommand(subcmd: str, rest: list[str]) -> None:
    """Dispatch internal child subcommands invoked by Supervisor or API probes."""
    if subcmd == "worker":
        from . import feishu_worker

        sys.argv = ["app.feishu_worker", *rest]
        feishu_worker.main()
        return

    if subcmd == "check-paper":
        from . import feishu_worker

        args = list(rest)
        if args and "--check-paper" not in args:
            args = ["--check-paper", *args]
        sys.argv = ["app.feishu_worker", *args]
        feishu_worker.main()
        return

    if subcmd == "probe-paper":
        from . import paper_probe

        sys.argv = ["app.paper_probe", *rest]
        paper_probe.run()
        return

    if subcmd == "probe-schedule":
        from . import schedule_probe

        sys.argv = ["app.schedule_probe", *rest]
        schedule_probe.main()
        return

    raise SystemExit(f"Unsupported --subcommand: {subcmd}")


def _env_truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes"}


def parse_main_args(argv: list[str] | None = None) -> argparse.Namespace:
    env_desktop = _env_truthy("MONITOR_DESKTOP_MODE")
    parser = argparse.ArgumentParser(
        prog="openreview-tracker",
        description="OpenReview Tracker local web console and desktop sidecar",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("MONITOR_HOST", "127.0.0.1"),
        help="Bind host (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (default: 8766, or 0 for auto-assigned port in --desktop-mode)",
    )
    parser.add_argument(
        "--data-dir",
        default=os.getenv("MONITOR_DATA_DIR") or str(default_data_dir()),
        help="Directory for encrypted settings, sessions, and SQLite state",
    )
    parser.add_argument(
        "--desktop-mode",
        action="store_true",
        default=env_desktop,
        help="Enable passwordless local desktop mode authenticated by MONITOR_DESKTOP_TOKEN",
    )
    parser.add_argument(
        "--desktop-token",
        default=os.getenv("MONITOR_DESKTOP_TOKEN", ""),
        help="Bootstrap token for --desktop-mode (defaults to MONITOR_DESKTOP_TOKEN env)",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Automatically open the monitor URL in the default browser once ready",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {_app_version()}",
    )
    args = parser.parse_args(argv)
    if args.port is None:
        env_port = os.getenv("MONITOR_PORT", "").strip()
        if env_port:
            args.port = int(env_port)
        else:
            args.port = 0 if args.desktop_mode else 8766
    return args


def _bind_socket(host: str, port: int) -> tuple[socket.socket, int]:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    bound_port = int(sock.getsockname()[1])
    return sock, bound_port


def _display_url(host: str, port: int) -> str:
    display_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    if ":" in display_host and not display_host.startswith("["):
        display_host = f"[{display_host}]"
    return f"http://{display_host}:{port}"


def _terminate_own_posix_process_group(*, grace: float = 0.4) -> None:
    """When this sidecar leads its own isolated POSIX process group, wipe any remaining child processes."""
    if os.name != "posix":
        return
    try:
        pid = os.getpid()
        pgid = os.getpgrp()
    except OSError:
        return
    if pgid <= 1 or pgid != pid:
        return
    # Only broadcast SIGTERM to the group if our own SIGTERM disposition won't kill us before
    # we can escalate any SIGTERM-ignoring survivors to SIGKILL.
    try:
        sigterm_handler = signal.getsignal(signal.SIGTERM)
    except Exception:
        sigterm_handler = signal.SIG_DFL
    if sigterm_handler not in (signal.SIG_DFL, None):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
        if grace > 0:
            time.sleep(grace)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _hard_exit_sidecar_process(*, on_force_shutdown=None, group_grace: float = 0.4) -> None:
    if on_force_shutdown is not None:
        try:
            on_force_shutdown()
        except Exception:
            pass
    _terminate_own_posix_process_group(grace=group_grace)
    os._exit(0)


def _start_parent_pipe_watchdog(
    server,
    *,
    stream=None,
    on_eof=None,
    on_shutdown=None,
    on_force_shutdown=None,
    hard_exit_seconds: float = 6.0,
) -> threading.Thread | None:
    """Watch inherited desktop stdin pipe; trigger graceful + group-safe shutdown immediately on EOF."""
    target = stream if stream is not None else getattr(sys.stdin, "buffer", sys.stdin)
    if target is None:
        return None

    def _watch() -> None:
        try:
            while True:
                chunk = target.read(64)
                if not chunk:
                    break
        except Exception:
            pass
        if on_eof is not None:
            on_eof()
            return
        server.should_exit = True
        if hard_exit_seconds > 0:
            timer = threading.Timer(
                hard_exit_seconds,
                _hard_exit_sidecar_process,
                kwargs={"on_force_shutdown": on_force_shutdown},
            )
            timer.daemon = True
            timer.start()
        if on_shutdown is not None:
            try:
                on_shutdown()
            except Exception:
                pass

    thread = threading.Thread(target=_watch, name="desktop-parent-watchdog", daemon=True)
    thread.start()
    return thread


def run_server(args: argparse.Namespace) -> None:
    from uvicorn.config import Config as UvicornConfig
    from uvicorn.server import Server as UvicornServer
    from .monitor_web import create_app, terminate_active_subprocesses

    data_dir = Path(args.data_dir).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["MONITOR_DATA_DIR"] = str(data_dir)

    if args.desktop_mode:
        token = (args.desktop_token or "").strip() or secrets.token_urlsafe(32)
        os.environ["MONITOR_DESKTOP_MODE"] = "1"
        os.environ["MONITOR_DESKTOP_TOKEN"] = token

    sock, bound_port = _bind_socket(args.host, args.port)
    url = _display_url(args.host, bound_port)
    app = create_app(directory=str(data_dir))

    def _emit_ready():
        payload = json.dumps({"url": url, "port": bound_port}, separators=(",", ":"))
        print(f"{READY_PREFIX}{payload}", flush=True)
        if args.open_browser:
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()

    class _ReadySignalServer(UvicornServer):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                _emit_ready()

    config = UvicornConfig(
        app=app,
        host=args.host,
        port=bound_port,
        log_level=os.getenv("MONITOR_LOG_LEVEL", "warning" if args.desktop_mode else "info"),
        access_log=not args.desktop_mode,
    )
    server = _ReadySignalServer(config)
    if args.desktop_mode and _env_truthy("MONITOR_DESKTOP_PARENT_PIPE"):
        def _eof_shutdown():
            # Immediately terminate in-flight short-lived children (check-paper, probes) so blocked
            # request handlers release Uvicorn to run lifespan teardown and stop Supervisor cleanly.
            terminate_active_subprocesses(grace=1.5)

        def _force_shutdown():
            terminate_active_subprocesses(grace=0.4)
            sup = getattr(getattr(app, "state", None), "supervisor", None)
            if sup is not None:
                sup.halt.set()
                sup.stop_process(grace=0.4)

        _start_parent_pipe_watchdog(
            server,
            on_shutdown=_eof_shutdown,
            on_force_shutdown=_force_shutdown,
        )
    try:
        server.run(sockets=[sock])
    finally:
        try:
            sock.close()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> None:
    raw = list(sys.argv[1:] if argv is None else argv)
    if len(raw) >= 2 and raw[0] == "--subcommand":
        dispatch_subcommand(raw[1], raw[2:])
        return
    if raw and raw[0].startswith("--subcommand="):
        subcmd = raw[0].split("=", 1)[1]
        dispatch_subcommand(subcmd, raw[1:])
        return
    args = parse_main_args(raw)
    run_server(args)


if __name__ == "__main__":
    main()
