"""Starting and stopping the server process of a backend. Everything here comes from the config file, never from a request."""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Iterable
from pathlib import Path

from .config import ServiceConfig


class ServiceError(RuntimeError):
    pass


class Service:
    def __init__(self, cfg: ServiceConfig, env: dict[str, str] | None = None, hidden: Iterable[str] = ()):
        """`env`: added to the environment of a process; `hidden`: variables of ours that are none of its business."""
        self.cfg, self.env, self.hidden = cfg, env or {}, frozenset(hidden)
        self.proc: asyncio.subprocess.Process | None = None

    @property
    def managed(self) -> bool:
        return self.cfg.type != "none"

    def exit_code(self) -> int | None:
        """The exit code of a process we started and that has ended."""
        return self.proc.returncode if self.proc else None

    async def start(self) -> None:
        c = self.cfg
        if not self.managed or self.proc and self.proc.returncode is None:
            return
        log = None
        try:
            if c.log:
                Path(c.log).parent.mkdir(parents=True, exist_ok=True)
                log = open(c.log, "ab")
            self.proc = await asyncio.create_subprocess_exec(
                *c.command, cwd=c.cwd, env=self._environment(),
                stdin=asyncio.subprocess.DEVNULL, stdout=log or asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            raise ServiceError(f"{e.filename or c.command[0]}: {e.strerror}") from None
        finally:
            if log:
                log.close()

    def _environment(self) -> dict[str, str]:
        ours = {k: v for k, v in os.environ.items() if k not in self.hidden}
        return ours | {k: str(v) for k, v in self.cfg.env.items()} | self.env

    async def stop(self) -> None:
        if not self.managed:
            return
        if not self.proc:
            raise ServiceError("the process was not started by Inferry, so Inferry does not stop it")
        if self.proc.returncode is not None:
            return
        self._signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(self.proc.wait(), self.cfg.stop_timeout_s)
        except TimeoutError:
            self._signal(signal.SIGKILL)
            await self.proc.wait()

    def _signal(self, sig: int) -> None:
        try:
            os.killpg(self.proc.pid, sig)     # start_new_session: the group is this process and its children only
        except ProcessLookupError:
            pass

    async def close(self) -> None:
        """Inferry is exiting: end the process it started."""
        if self.proc:
            await self.stop()
