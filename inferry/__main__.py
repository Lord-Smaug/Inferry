"""The command line: the server itself, `init` and `service`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import resource
import signal
import socket
import sqlite3
import sys
from pathlib import Path

from aiohttp import web

from . import __version__, config, install
from .api import create_app
from .hardware import Hardware
from .runtime import Runtime
from .store import Store

log = logging.getLogger("inferry")

# Closes connections that send nothing, or a request header without an end. Longer than HTTP clients keep idle ones.
IDLE_CONNECTION_S = 120


async def serve(cfg: config.Config, path: Path, store: Store, sock: socket.socket) -> None:
    runtime = Runtime(cfg, store, Hardware(cfg.gpu_index))
    loop, stop, at_once, ready = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event(), False

    def on_stop() -> None:
        (at_once if stop.is_set() else stop).set()     # asked twice: do not wait for the running requests

    def on_reload() -> None:
        if not ready:
            return                                     # the file was read a moment ago
        try:
            runtime.reload(config.load(path))
        except config.ConfigError as e:
            runtime.event("error", "reload", f"the new configuration is not used: {e}")

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, on_stop)
    loop.add_signal_handler(signal.SIGHUP, on_reload)
    runner = web.AppRunner(create_app(runtime), handler_cancellation=True, shutdown_timeout=3, access_log=None,
                           keepalive_timeout=IDLE_CONNECTION_S)
    try:
        await runner.setup()
        await web.SockSite(runner, sock).start()
        ready = True
        log.info("Inferry %s: http://%s:%d/", __version__, cfg.server.host, sock.getsockname()[1])
        await stop.wait()
        await runtime.drain(at_once)
    finally:
        await runner.cleanup()


def main() -> None:
    ap = argparse.ArgumentParser(prog="inferry", description="Router and GPU scheduler for local inference engines. "
                                                             "Without a command it runs the server.")
    ap.add_argument("--config", type=Path, metavar="FILE", help="default: $INFERRY_CONFIG, ./config.yaml, "
                                                                "~/.config/inferry/config.yaml, /etc/inferry/config.yaml")
    ap.add_argument("--check", action="store_true", help="check the config and exit")
    ap.add_argument("--version", action="version", version=f"inferry {__version__}")
    commands = ap.add_subparsers(dest="command", metavar="[COMMAND]")
    p = commands.add_parser("init", help="write a first config, never over an existing one")
    p.add_argument("folder", nargs="?", type=Path, default=install.config_home() / "inferry")
    p = commands.add_parser("service", help="run Inferry in the background, as a systemd service of yours")
    p.add_argument("action", choices=["install", "remove"])
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.command == "init":
            print(*install.init(args.folder), sep="\n")
        elif args.command == "service" and args.action == "remove":
            print("the service is removed" if install.remove_service() else "there is no service of yours")
        else:
            run(args)
    except (install.InstallError, config.ConfigError) as e:
        sys.exit(f"inferry: {e}")


def run(args: argparse.Namespace) -> None:
    named = args.config or os.environ.get("INFERRY_CONFIG")
    path = Path(named) if named else install.find_config()
    if not path.exists():
        raise config.ConfigError(f"there is no config at {path}" + ("" if named else "; make one with: inferry init"))
    cfg = config.load(path)
    missing = install.missing_programs(cfg)
    if args.check:
        print(f"ok: {path}: {len(cfg.models)} models, {len(cfg.backends)} backends")
        print(*(f"but {m}" for m in missing), sep="\n", end="\n" if missing else "")
        return
    for m in missing:
        log.warning("%s", m)
    if args.command == "service":
        unit = install.install_service(path, cfg)
        print(f"installed and started: {unit}\nstate: systemctl --user status inferry\n"
              f"log:   journalctl --user -u inferry\nto start it at boot, before you log in: loginctl enable-linger")
        return
    host, port = cfg.server.host, cfg.server.port
    try:                                               # first of all: a second copy must not touch the engines
        sock = socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET)
    except OSError as e:
        sys.exit(f"inferry: cannot listen on {host}:{port}: {os.strerror(e.errno) if e.errno and e.errno > 0 else e}")
    data = path.resolve().parent / cfg.server.data_dir
    try:
        store = Store(data / "inferry.db", cfg.server.history_days)
    except (OSError, sqlite3.Error) as e:
        sys.exit(f"inferry: cannot open the history in {data}: {e}")
    # The usual 1024 open files are 1024 connections: one careless or hostile client could take them all.
    resource.setrlimit(resource.RLIMIT_NOFILE, (resource.getrlimit(resource.RLIMIT_NOFILE)[1],) * 2)
    asyncio.run(serve(cfg, path, store, sock))


if __name__ == "__main__":
    main()
