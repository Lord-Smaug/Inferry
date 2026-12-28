"""Carries out what the scheduler decides: one loop, one GPU transition at a time."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter
from dataclasses import replace
from ipaddress import ip_address

import aiohttp

from . import engines
from .config import FIXED_SERVER_KEYS, Config, ServerConfig
from .engines import EngineBusy, EngineDenied, EngineError, Live, Status
from .hardware import Hardware
from .scheduler import Job, Phase, Scheduler
from .services import ServiceError
from .store import Store, plain

log = logging.getLogger("inferry")


def _sec(s: float) -> str:
    return f"{s:.1f} s"


def exposed(server: ServerConfig) -> str | None:
    """What anyone on the network may do, when the server listens beyond this machine without keys."""
    try:
        local = server.host == "localhost" or ip_address(server.host).is_loopback
    except ValueError:
        local = False
    open_to_all = [what for what, key in (("use the models", server.api_keys),
                                          ("control the GPU in the dashboard", server.admin_key_env or server.api_keys))
                   if not key]
    if local or not open_to_all:
        return None
    return (f"listening on {server.host} without keys: anyone who can reach port {server.port} can "
            f"{' and '.join(open_to_all)}; see api_keys")


class JobFailed(Exception):
    """A waiting job ended without running."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class Runtime:
    MAX_LOAD_FAILURES = 3
    POLL_S = 2.0
    BUSY_RETRY_S = 3.0
    BARRIER_RETRY_S = 1.0
    REFUSAL_REPEAT_S = 60.0  # the same refusal is told at most this often
    MAX_REFUSALS = 30        # and so many different ones in that time: anyone may cause them, also without a key
    SETTLE_S = 60.0          # how long a cut-off request may take to leave the engine before its slot is reused

    def __init__(self, cfg: Config, store: Store, hardware: Hardware):
        self.cfg, self.store, self.hw = cfg, store, hardware
        self.sched = Scheduler({m.id: m.policy for m in cfg.models.values()},
                               [m.id for m in cfg.models.values() if not m.gpu])
        self.engines: dict[str, engines.Engine] = {}
        self.http: aiohttp.ClientSession | None = None
        self.jobs: dict[str, Job] = {}
        self.status: dict[str, Status] = {}
        self.live = Live()
        self.problem: str | None = None         # what keeps the current transition from finishing
        self.blocker: str | None = None         # the model whose engine is to blame for it, if one is
        # model: since when its engine is "silent", refuses to "unload" or "denied" us
        self.faults: dict[str, tuple[float, str]] = {}
        self.stuck: set[str] = set()            # faults that have lasted too long and were told
        self.intruders: set[str] = set()        # models loaded behind our back while another one owns the GPU
        self.failures: Counter[str] = Counter()
        self.counters: Counter[tuple] = Counter()
        self.refusals: dict[str, float] = {}    # what was told lately, and when
        self.draining = False
        self.started_at = time.time()
        self.estimates: tuple[dict, dict] = ({}, {})
        self._span: int | None = None
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._transition: asyncio.Task | None = None
        self._generation = 0
        self._lost_polls = 0
        self._gpu = asyncio.Lock()              # one load or unload command at a time, whoever sends it
        self._next: Config | None = None        # a reloaded config that waits for the running requests

    # ---- life cycle

    async def start(self) -> None:
        # force_close: an engine may close an idle connection just as a request goes out on it, and a POST is not repeated
        self.http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0, force_close=True))
        self.engines = {b.id: engines.create(b, self.http, self.cfg.key_names) for b in self.cfg.backends.values()}
        self.estimates = self.store.durations()
        self.hw.sample()
        if risk := exposed(self.cfg.server):
            self.event("warning", "exposed", risk)
        if self.store.flag("paused"):
            self.sched.paused = True
            self.event("info", "pause", "still paused, as before the restart")
        await self._reconcile_at_start()
        self._spawn(self._loop())
        self._spawn(self._monitor())

    def fail_waiting(self) -> None:
        for job in list(self.jobs.values()):
            self._fail(job, JobFailed(503, "shutting_down", "Inferry is shutting down"))

    async def drain(self, enough: asyncio.Event) -> None:
        """Before a stop: let the running requests finish. New ones queue up meanwhile and are told to retry at the end."""
        self.sched.held = "stopping"
        limit = self.cfg.server.drain_timeout_s
        deadline = time.monotonic() + limit
        if n := sum(j.started is not None for j in self.jobs.values()):
            self.event("info", "stopping", f"stopping: {n} running request(s) may finish within {limit:g} s")
        while any(j.started is not None for j in self.jobs.values()):
            if enough.is_set() or time.monotonic() > deadline:
                self.event("warning", "stopping", "stopping without waiting for the running requests any longer")
                for job in list(self.jobs.values()):
                    self._give_up(job)
                break
            await asyncio.sleep(0.1)

    async def stop(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._close_span()
        for e in self.engines.values():
            try:
                await e.service.close()
            except ServiceError as err:
                log.warning("%s", err)
        await self.http.close()

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._ended)
        return t

    def _ended(self, t: asyncio.Task) -> None:
        self._tasks.discard(t)
        if not t.cancelled() and t.exception():
            log.error("a background task failed", exc_info=t.exception())

    def engine(self, model: str) -> engines.Engine:
        return self.engines[self.cfg.models[model].backend]

    def event(self, level: str, kind: str, text: str, model: str | None = None) -> None:
        text = plain(text)
        self.store.add_event(level, kind, text, model)
        log.log({"info": logging.INFO, "warning": logging.WARNING}.get(level, logging.ERROR), "%s: %s",
                model or "gpu", text)

    def refused(self, text: str) -> None:
        now = time.monotonic()
        self.refusals = {k: t for k, t in self.refusals.items() if now - t < self.REFUSAL_REPEAT_S}
        if text not in self.refusals and len(self.refusals) >= self.MAX_REFUSALS:
            text = "many refused requests: the others are not listed"
        if text not in self.refusals:
            self.refusals[text] = now
            self.event("warning", "refused", text)

    def wake(self) -> None:
        self._wake.set()

    async def _reconcile_at_start(self) -> None:
        await self._poll_status()
        loaded = [m for m, s in self.status.items() if s.loaded and self.cfg.models[m].gpu]
        if loaded:
            loaded.sort(key=lambda m: (not self.status[m].busy, -self.cfg.models[m].policy.priority))
            self._adopt(loaded[0])
            self.intruders = set(loaded[1:])

    def _adopt(self, model: str) -> None:
        self.sched.adopt(model, time.monotonic())
        self._open_span(model, "ready")
        self.event("info", "adopt", "was already loaded; Inferry took it over", model)

    # ---- a new config

    def reload(self, cfg: Config) -> None:
        """Take over a new config between two requests. Waiting requests keep their places."""
        if self.sched.held == "stopping":
            return
        self._next = cfg
        if not self.sched.held:
            self.sched.held = "reload"
            self._spawn(self._reload())
        self.wake()

    def _keeps(self, model: str, cfg: Config) -> bool:
        """Whether a loaded model is served in exactly the same way under the new config."""
        a, b = self.cfg.models[model], cfg.models.get(model)
        return bool(b) and (a.backend, a.upstream, a.gpu) == (b.backend, b.upstream, b.gpu) \
            and self.cfg.backends[a.backend] == cfg.backends[b.backend]

    async def _reload(self) -> None:
        s = self.sched
        try:
            while True:
                if s.held != "reload":
                    return
                keep = s.phase is Phase.READY and self._keeps(s.owner, self._next)
                if not any(s.active.values()) and (keep or s.phase is Phase.EMPTY):
                    old = self.cfg
                    gone = [b for b, c in old.backends.items() if self._next.backends.get(b) != c]
                    for b in gone:                      # ends a process Inferry started, before its successor needs the port
                        try:
                            await self.engines[b].service.close()
                        except ServiceError as e:
                            log.warning("%s: %s", b, e)
                    if all(self._next.backends.get(b) != old.backends[b] for b in gone):
                        self._apply(self._next)
                        return
                elif s.phase is Phase.READY and not keep:
                    s.evict = True
                self.wake()
                await asyncio.sleep(0.05)
        finally:
            if s.held == "reload":
                s.held = None
            self.wake()

    def _apply(self, cfg: Config) -> None:
        old = self.cfg
        fixed = [k for k in FIXED_SERVER_KEYS if getattr(old.server, k) != getattr(cfg.server, k)]
        cfg = replace(cfg, server=replace(cfg.server, **{k: getattr(old.server, k) for k in fixed}))
        if cfg.gpu_index != old.gpu_index:
            fixed.append("gpu_index")
            cfg = replace(cfg, gpu_index=old.gpu_index)
        for m in old.models.keys() - cfg.models.keys():
            for job in list(self.sched.queues[m]):
                self._fail(job, JobFailed(404, "model_not_found", f"the model {m!r} was removed from the configuration"))
            self.failures.pop(m, None)
            self._recovered(m)
        self.engines = {b: self.engines[b] if old.backends.get(b) == c else engines.create(c, self.http, cfg.key_names)
                        for b, c in cfg.backends.items()}
        self.sched.configure({m.id: m.policy for m in cfg.models.values()},
                             [m.id for m in cfg.models.values() if not m.gpu])
        self.cfg, self.store.keep_days = cfg, cfg.server.history_days
        self.status = {m: s for m, s in self.status.items() if m in cfg.models}
        self.intruders &= cfg.models.keys()
        self._generation += 1                       # a poll under way asked the old engines
        self.event("info", "reload", f"configuration reloaded: {len(cfg.models)} models")
        if fixed:
            self.event("warning", "reload", f"these changes need a restart: {', '.join(fixed)}")
        if (risk := exposed(cfg.server)) and risk != exposed(old.server):
            self.event("warning", "exposed", risk)

    # ---- spans on the timeline

    def _open_span(self, model: str, kind: str) -> None:
        self._close_span()
        self._span = self.store.open_span(model, kind, time.time())

    def _close_span(self, ok: bool | None = None) -> None:
        if self._span is not None:
            self.store.touch_span(self._span, time.time(), ok)
            self._span = None

    # ---- requests

    def submit(self, model: str, meta: dict) -> Job:
        """Queue a request. Await job.meta['turn'] for its turn, then call finish() exactly once."""
        if sum(map(len, self.sched.queues.values())) >= self.cfg.server.max_queue_depth:
            raise JobFailed(429, "queue_full", "the queue is full")
        job = Job(uuid.uuid4().hex[:12], model, time.monotonic(),
                  {**meta, "t": time.time(), "turn": asyncio.get_running_loop().create_future()})
        self.jobs[job.id] = job
        self.sched.submit(job)
        self.wake()
        return job

    def retry(self, job: Job) -> None:
        """The engine was gone before it saw the request: wait for the next turn at the same place in the queue."""
        job.meta["turn"] = asyncio.get_running_loop().create_future()
        self.sched.requeue(job)
        if self.sched.owner == job.model and self.sched.phase is Phase.READY:
            self._lost(job.model)
        self.wake()

    def _fail(self, job: Job, error: JobFailed) -> None:
        if self.sched.cancel(job) and not job.meta["turn"].done():
            job.meta["turn"].set_exception(error)

    def finish(self, job: Job, outcome: str, error: str | None = None, *, clean: bool = True, **numbers) -> None:
        """The request is over for its client. `clean` False: the engine may still be working on it."""
        if self.jobs.pop(job.id, None) is None:
            return
        now = time.monotonic()
        waited = (job.started or now) - job.arrival
        run = now - job.started if job.started is not None else None
        self.store.add_request(id=job.id, t=time.time(), model=job.model, client=job.meta.get("client"),
                               path=job.meta.get("path"), stream=bool(job.meta.get("stream")), wait_s=waited,
                               run_s=run, outcome=outcome, error=error, **numbers)
        self.counters[job.model, outcome] += 1
        self.estimates = self.store.durations()
        if job.started is None:
            self.sched.cancel(job)
        elif clean:
            self.sched.finish(job, now)
        else:
            self._spawn(self._settle(job))
        self.wake()

    async def _settle(self, job: Job) -> None:
        """Hold the slot of a cut-off request until the engine is seen idle."""
        try:
            engine, model = self.engine(job.model), self.cfg.models[job.model]
            deadline = time.monotonic() + self.SETTLE_S
            await asyncio.sleep(0.2)
            while time.monotonic() < deadline and len(self.sched.active[job.model]) == 1:
                if (await engine.status(model)).busy is False:
                    break
                await asyncio.sleep(0.5)
        finally:
            self.sched.finish(job, time.monotonic())
            self.wake()

    def cancel(self, job_id: str) -> bool:
        """The operator's cancel, for a waiting or a running request."""
        job = self.jobs.get(job_id)
        if not job:
            return False
        if job.started is None:
            self._fail(job, JobFailed(400, "cancelled_by_operator", "the request was cancelled in the Inferry dashboard"))
        else:
            job.meta["cancelled"] = True
            if abort := job.meta.get("abort"):
                abort()
        self.wake()
        return True

    # ---- operator

    def pause(self) -> None:
        if not self.sched.paused:
            self.sched.paused, self.sched.manual = True, None
            self.store.set_flag("paused", True)
            self.event("info", "pause", "paused: running requests will finish, the model will be unloaded, "
                                        "new requests will wait in the queue")
            self.wake()

    def resume(self) -> None:
        if self.sched.paused:
            self.sched.paused = False
            self.store.set_flag("paused", False)
            self.faults.clear()                     # what an engine did during the pause is no reason to refuse at once
            self.event("info", "resume", "resumed")
            self.wake()

    def request_load(self, model: str) -> None:
        self.failures.pop(model, None)
        self.sched.cooldown.pop(model, None)
        if not (self.sched.owner == model and self.sched.phase in (Phase.READY, Phase.LOADING)):
            self.sched.manual = model
            self.event("info", "manual", "load requested from the dashboard", model)
        self.wake()

    def request_unload(self, model: str) -> bool:
        if self.sched.owner != model or self.sched.phase is not Phase.READY:
            return False
        self.sched.evict = True
        self.event("info", "manual", "unload requested from the dashboard", model)
        self.wake()
        return True

    # ---- the loop

    async def _loop(self) -> None:
        while True:
            try:
                await self._turn()
            except Exception:  # noqa: BLE001 - every client waits on this loop: it must survive a bug
                log.exception("the scheduling loop failed; going on")
                await asyncio.sleep(1)

    async def _turn(self) -> None:
        self._wake.clear()
        now = time.monotonic()
        d = self.sched.decide(now)
        self.draining = d.draining
        for job in d.start:
            self.sched.start(job, now)
            if not job.meta["turn"].done():
                job.meta["turn"].set_result(None)
        if d.load:
            self.sched.begin_load(d.load, now)
            self._begin(self._do_load(d.load))
        elif d.unload:
            self.sched.begin_unload()
            self._begin(self._do_unload(self.sched.owner, d.hold))
        timeout = None if d.wake_at is None else max(0.0, d.wake_at - time.monotonic())
        try:
            await asyncio.wait_for(self._wake.wait(), timeout)
        except TimeoutError:
            pass

    def _begin(self, coro) -> None:
        self._generation += 1
        self._trouble(None)
        self._transition = self._spawn(self._guard(coro))

    async def _guard(self, coro) -> None:
        try:
            async with self._gpu:
                await coro
        except Exception as e:  # noqa: BLE001 - a bug here must not leave the GPU locked for good
            log.exception("a GPU transition failed")
            if self.sched.phase is Phase.LOADING:
                await self._load_failed(self.sched.owner, f"{type(e).__name__}: {e}")
            elif self.sched.phase is Phase.UNLOADING:
                self.sched.abort_unload()
        finally:
            self._generation += 1
            self._trouble(None)
            self.wake()

    # ---- what keeps the GPU from being released

    def _trouble(self, text: str | None, blocker: str | None = None) -> None:
        """What the current transition waits for. `blocker`: the model whose engine does not do its part."""
        self.problem, self.blocker = text, blocker

    def _fault(self, model: str, kind: str) -> None:
        self.faults.setdefault(model, (time.monotonic(), kind))

    def _denied(self, model: str, why: str) -> None:
        if self.faults.get(model, (0, ""))[1] != "denied":
            self.faults[model] = (time.monotonic(), "denied")
            self.event("error", "denied", why, model)

    @staticmethod
    def _give_up(job: Job) -> bool:
        """Break the connection to the engine; the client is told that the answer broke off."""
        if job.meta.get("given_up") or not (abort := job.meta.get("abort")):
            return False
        job.meta["given_up"] = True
        abort()
        return True

    def _recovered(self, model: str) -> None:
        self.faults.pop(model, None)
        if model in self.stuck:
            self.stuck.discard(model)
            self.event("info", "recovered", "the engine works again", model)

    def _hung(self, model: str) -> bool:
        if self.faults.get(model, (0, ""))[1] == "denied":
            return True                             # a wrong key does not mend itself
        limit = self.cfg.backends[self.cfg.models[model].backend].stuck_timeout_s
        return limit is not None and model in self.faults and time.monotonic() - self.faults[model][0] >= limit

    def _check_stuck(self) -> None:
        """Nothing may load beside an engine that perhaps still holds VRAM. But when that lasts, waiting is no answer."""
        s, m = self.sched, self.sched.owner
        if m and s.phase is Phase.READY and self._hung(m) and self.faults[m][1] == "silent":
            limit = self.cfg.backends[self.cfg.models[m].backend].stuck_timeout_s
            for job in s.active[m]:
                heard = max(job.started, job.meta.get("heard", 0))
                if time.monotonic() - heard >= limit and self._give_up(job):
                    self.event("error", "hung", f"neither answers nor reports its state for {limit:g} s; "
                                                f"giving up on the running request", m)
                    s.evict = True
        if (b := self.blocker) and self._hung(b) and not s.paused:
            waiting = [j for m, q in s.queues.items() if m not in s.cpu_models for j in q]
            if waiting and b not in self.stuck:
                self.stuck.add(b)
                self.event("error", "stuck", f"the GPU is not released, so waiting requests are refused: {self.problem}", b)
            for job in waiting:
                self._fail(job, JobFailed(503, "gpu_stuck", f"the GPU cannot be released: {self.problem}"))
            if waiting:
                self.wake()

    async def _do_load(self, model: str) -> None:
        cfg, engine, sched = self.cfg.models[model], self.engine(model), self.sched
        manual = sched.manual == model

        def unwanted() -> bool:
            return bool(sched.held or sched.paused or not (sched.queues[model] or manual)
                        or sched.manual and sched.manual != model)

        if not await self._clear_gpu(model, unwanted):
            sched.abort_load()
            return
        # The memory may still be coming back from the previous model, or another program holds it.
        while cfg.min_free_vram_mib and (free := self.hw.free_vram_mib()) is not None and free < cfg.min_free_vram_mib:
            if unwanted():
                sched.abort_load()
                return
            if self.problem is None:
                self.event("warning", "vram", f"{free} MiB of VRAM free, {cfg.min_free_vram_mib} needed: waiting for "
                                              f"other programs to release memory", model)
            self._trouble(f"{free} MiB of VRAM free, {cfg.min_free_vram_mib} needed")
            await asyncio.sleep(1)
        self._trouble(None)
        self._open_span(model, "load")
        began = time.monotonic()
        try:
            await engine.load(cfg)
        except EngineError as e:
            self._close_span(ok=False)
            await self._load_failed(model, str(e), final=isinstance(e, EngineDenied))
            return
        took = time.monotonic() - began
        self._close_span(ok=True)
        self.failures.pop(model, None)
        self._recovered(model)
        self.estimates = self.store.durations()
        self.status[model] = Status(up=True, loaded=True)
        sched.on_loaded(time.monotonic())
        self._open_span(model, "ready")
        self.event("info", "loaded", f"loaded in {_sec(took)}", model)

    async def _clear_gpu(self, model: str, unwanted) -> bool:
        """The release barrier: every other GPU model must be reported unloaded before this one may load.
        False when the load is no longer wanted."""
        others = [m for m in self.cfg.models.values() if m.gpu and m.id != model]
        while True:
            found = await asyncio.gather(*(self.engine(m.id).status(m) for m in others))
            held = [(m, s) for m, s in zip(others, found) if s.loaded is not False]
            if not held:
                self._trouble(None)
                return True
            if unwanted():
                return False
            for m, s in held:
                if s.loaded is None:
                    if s.denied:
                        self._denied(m.id, s.denied)
                    self._fault(m.id, "silent")
                    self._trouble(f"{m.id}: {s.denied or 'the engine does not report whether its VRAM is free'}", m.id)
                    if self._hung(m.id) and await self._stop_service(m.id):
                        self._recovered(m.id)
                    continue
                self._trouble(f"{m.id} was loaded bypassing Inferry; unloading it")
                try:
                    await self.engine(m.id).unload(m)
                    self._recovered(m.id)
                    self.event("warning", "conflict", "was loaded bypassing Inferry; unloaded", m.id)
                except EngineBusy:
                    self._recovered(m.id)
                    self._trouble(f"{m.id} is busy with a request that bypassed Inferry")
                except EngineError as e:
                    self._fault(m.id, "unload")
                    self._trouble(f"{m.id} cannot be unloaded: {e}", m.id)
            await asyncio.sleep(self.BARRIER_RETRY_S)

    async def _stop_service(self, model: str) -> bool:
        """The last resort against an engine that does not release the GPU, where the config allows it."""
        engine = self.engine(model)
        if not engine.cfg.stop_service_if_unload_fails:
            return False
        try:
            await engine.service.stop()
        except ServiceError as e:
            self._trouble(f"{self.problem}; the service cannot be stopped: {e}", model)
            return False
        self.event("warning", "service_stop", "service stopped because the regular unload failed", model)
        return True

    async def _load_failed(self, model: str, why: str, final: bool = False) -> None:
        self.failures[model] = self.MAX_LOAD_FAILURES if final else self.failures[model] + 1
        n = self.failures[model]
        self.event("error", "load_failed", f"failed to load{'' if final else f' (attempt {n})'}: {why}", model)
        # A half-finished load may hold memory. Nothing else loads until the engine says the model is gone.
        cfg, engine = self.cfg.models[model], self.engine(model)
        # A reload may bring the key or the address that was wrong; the barrier looks at every engine again after it.
        while self.sched.held != "reload" and (st := await engine.status(cfg)).loaded is not False:
            if st.denied:
                self._denied(model, st.denied)
            self._fault(model, "unload")
            self._trouble(f"load failed ({why}); waiting for the engine to release memory", model)
            try:
                await engine.unload(cfg)
            except EngineError as e:
                self._trouble(f"load failed, and so did the unload: {e}", model)
            await asyncio.sleep(self.BUSY_RETRY_S)
        self._recovered(model)
        if n >= self.MAX_LOAD_FAILURES:
            told = f"{model} failed to load{'' if final else f' {n} times'}: {why}"
            for job in list(self.sched.queues[model]):
                self._fail(job, JobFailed(503, "model_load_failed", told))
            self.failures.pop(model)
        self.sched.on_load_failed(time.monotonic(), retry_in=min(300, 5 * 3 ** (n - 1)))

    async def _do_unload(self, model: str, reason: str | None) -> None:
        cfg, engine, sched = self.cfg.models[model], self.engine(model), self.sched
        began, reported, last_error = time.monotonic(), False, None
        while True:
            try:
                await engine.unload(cfg)
                break
            except EngineBusy:
                self._recovered(model)
                self._trouble("the engine is busy with a request that bypassed Inferry")
                if not reported:
                    self.event("warning", "external", "unload is waiting: the engine is busy with a request that "
                                                              "bypassed Inferry", model)
                    reported = True
                sched.abort_unload()                    # is it still wanted? the model is intact, so ask again
                if reason is None:                      # the idle timer: the model is not idle after all
                    sched.touch(time.monotonic())
                again = sched.decide(time.monotonic())
                if not again.unload:
                    return
                sched.begin_unload()
            except EngineError as e:
                self._fault(model, "unload")
                self._trouble(f"cannot be unloaded: {e}", model)
                if str(e) != last_error:                # tried again every few seconds: tell it once
                    last_error = str(e)
                    self.event("error", "unload_failed", f"cannot be unloaded: {e}", model)
                if await self._stop_service(model):
                    while (await engine.status(cfg)).loaded is not False:
                        await asyncio.sleep(0.5)
                    break
                if sched.held == "reload" and self._hung(model):
                    # The new config may hold the cure. The barrier asks this engine again before anything loads.
                    self.event("warning", "reload", f"taking the new configuration without an unload: {e}", model)
                    self._close_span()
                    sched.on_lost()
                    return
            await asyncio.sleep(self.BUSY_RETRY_S)
        self._recovered(model)
        self._close_span()
        self.status[model] = Status(up=self.status.get(model, Status()).up, loaded=False)
        self.live = Live()
        sched.on_unloaded()
        why = {None: "idle", "paused": "paused", "manual": "requested from the dashboard"}.get(reason, "another model is waiting")
        self.event("info", "unloaded", f"unloaded in {_sec(time.monotonic() - began)}: {why}", model)

    # ---- watching what really happens

    async def _poll_status(self) -> None:
        models = list(self.cfg.models.values())
        found = await asyncio.gather(*(self.engine(m.id).status(m) for m in models))
        self.status = {m.id: s for m, s in zip(models, found)}
        for m, s in zip(models, found):
            if s.denied:
                self._denied(m.id, s.denied)
            elif s.loaded is None:
                self._fault(m.id, "silent")
            elif s.loaded is False or self.faults.get(m.id, (0, ""))[1] in ("silent", "denied"):
                self._recovered(m.id)

    async def _monitor(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(self.POLL_S)
            n += 1
            try:
                await self._observe(n)
            except Exception:  # noqa: BLE001
                log.exception("the monitor failed; going on")

    async def _observe(self, n: int) -> None:
        self.hw.sample()
        generation = self._generation
        await self._poll_status()
        self._check_stuck()
        owner = self.sched.owner if self.sched.phase is Phase.READY else None
        live = await self.engine(owner).live(self.cfg.models[owner]) if owner else Live()
        if generation != self._generation:           # the readings straddle a transition: they prove nothing
            return
        self.live = live
        await self._reconcile()
        if self._span is not None and n % 15 == 0:
            self.store.touch_span(self._span, time.time())
        if n % 1800 == 0:
            self.store.prune()

    def _lost(self, model: str) -> None:
        self._close_span()
        self.sched.on_lost()
        self._generation += 1
        self.event("warning", "lost", "the engine unloaded or stopped on its own", model)

    async def _reconcile(self) -> None:
        s = self.sched
        loaded = {m for m, st in self.status.items() if st.loaded and self.cfg.models[m].gpu}
        if s.phase is Phase.READY:
            st = self.status[s.owner]
            self._lost_polls = self._lost_polls + 1 if st.loaded is False else 0
            if self._lost_polls >= 2 and not s.active[s.owner]:
                self._lost_polls = 0
                self._lost(s.owner)
                self.wake()
            elif st.busy and not s.active[s.owner]:
                s.touch(time.monotonic())
                self.wake()
        elif s.phase is Phase.EMPTY and loaded:
            busy_first = sorted(loaded, key=lambda m: (not self.status[m].busy, m))
            self._adopt(busy_first[0])
            self.wake()
        if s.phase is not Phase.READY:
            self.intruders = set()
            return
        intruders = loaded - {s.owner}
        for m in intruders - self.intruders:
            self.event("warning", "conflict", f"loaded bypassing Inferry while {s.owner} owns the GPU; unloading it", m)
        self.intruders = intruders
        for m in intruders:
            if self.status[m].busy or self._gpu.locked():
                continue
            async with self._gpu:
                if s.phase is not Phase.READY or s.owner == m:
                    return
                try:
                    await self.engine(m).unload(self.cfg.models[m])
                except EngineError as e:
                    log.warning("%s: %s", m, e)
