"""The scheduling policy. Pure state machine: no I/O, no clock of its own, every call takes `now`.

One model owns the GPU at a time. The runtime asks `decide(now)` after every event and carries out the answer;
it reports back through on_loaded / on_unloaded / on_load_failed / on_lost.

  EMPTY -> LOADING -> READY -> UNLOADING -> EMPTY

The rules, strongest first:
  1. A running request is never interrupted, and nothing loads until the previous model is confirmed unloaded.
  2. A freshly loaded model serves the batch that was waiting for it. The batch is finite, so this starves nobody.
     Only a rival with a HIGHER priority or max_residency_s cuts it short, and never before the first request.
  3. A model keeps the GPU for min_residency_s after a switch (anti-thrash).
  4. When another model's request waits, the owner takes new requests for grace_s more, then drains.
     A rival with a LOWER priority instead waits until the owner has been idle for linger_s, or until the rival
     has waited max_queue_wait_s, or the owner has held the GPU for max_residency_s.
  5. With nobody waiting the model stays loaded until it has been idle for idle_unload_s.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import count
from typing import Any

from .config import Policy


class Phase(StrEnum):
    EMPTY = "empty"
    LOADING = "loading"
    READY = "ready"
    UNLOADING = "unloading"


@dataclass(eq=False)
class Job:
    id: str
    model: str
    arrival: float
    meta: dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    started: float | None = None


@dataclass
class Decision:
    start: list[Job] = field(default_factory=list)
    load: str | None = None
    unload: bool = False
    wake_at: float | None = None
    # Why the waiting requests wait, and until when at the earliest (None: until something finishes).
    hold: str | None = None
    hold_until: float | None = None
    draining: bool = False


@dataclass
class Turn:
    model: str
    jobs: list[Job]
    starts_in: float | None    # estimate, seconds from now; None when a needed measurement is missing
    needs_load: bool


class Scheduler:
    def __init__(self, policies: dict[str, Policy], cpu_models: Iterable[str] = ()):
        self.policies = policies
        self.cpu_models = frozenset(cpu_models)     # served beside the GPU owner, never scheduled on the GPU
        self.queues: dict[str, list[Job]] = {m: [] for m in policies}
        self.active: dict[str, set[Job]] = {m: set() for m in policies}
        self.phase = Phase.EMPTY
        self.owner: str | None = None
        self.load_began = 0.0
        self.ready_since = 0.0
        self.protected_until = 0.0
        self.last_busy = 0.0
        self.served = 0
        self.batch_seq = 0                          # requests up to this number were waiting when the owner loaded
        self.cooldown: dict[str, float] = {}
        self.paused = False
        self.manual: str | None = None              # a model the operator asked to load now
        self.evict = False                          # the operator asked to unload the owner now
        self.held: str | None = None                # "reload" or "stopping": running requests finish, none starts
        self._seq = count(1)

    # ---- requests

    def submit(self, job: Job) -> None:
        job.seq = next(self._seq)
        self.queues[job.model].append(job)

    def requeue(self, job: Job) -> None:
        """Put a started job that never reached the engine back at its original place."""
        self.active[job.model].discard(job)
        job.started = None
        q = self.queues[job.model]
        q.append(job)
        q.sort(key=lambda j: j.seq)

    def cancel(self, job: Job) -> bool:
        """Remove a waiting job. False when it is not waiting (already started or finished)."""
        if job in self.queues.get(job.model, ()):   # a reload may have taken the model away
            self.queues[job.model].remove(job)
            return True
        return False

    def finish(self, job: Job, now: float) -> None:
        self.active[job.model].discard(job)
        if job.model == self.owner:
            self.last_busy = now

    def configure(self, policies: dict[str, Policy], cpu_models: Iterable[str]) -> None:
        """New rules from a reloaded config. Nothing runs, and models that are gone have empty queues."""
        assert not any(self.active.values())
        self.policies, self.cpu_models = policies, frozenset(cpu_models)
        self.queues = {m: self.queues.get(m, []) for m in policies}
        self.active = {m: set() for m in policies}
        self.cooldown = {m: t for m, t in self.cooldown.items() if m in policies}
        if self.manual not in policies:
            self.manual = None

    def touch(self, now: float) -> None:
        """The owner is working for somebody outside this scheduler."""
        self.last_busy = now

    # ---- what happened to the GPU

    def begin_load(self, model: str, now: float) -> None:
        assert self.phase is Phase.EMPTY
        self.phase, self.owner, self.load_began = Phase.LOADING, model, now

    def on_loaded(self, now: float, *, protect: bool = True) -> None:
        self.phase = Phase.READY
        self.ready_since = self.last_busy = now
        self.protected_until = now + (self.policies[self.owner].min_residency_s if protect else 0)
        self.served = 0
        self.batch_seq = max((j.seq for j in self.queues[self.owner]), default=0)
        self.cooldown.pop(self.owner, None)
        if self.manual == self.owner:
            self.manual = None

    def on_load_failed(self, now: float, retry_in: float) -> None:
        self.cooldown[self.owner] = now + retry_in
        if self.manual == self.owner:
            self.manual = None
        self.phase, self.owner = Phase.EMPTY, None

    def abort_load(self) -> None:
        self.phase, self.owner = Phase.EMPTY, None

    def adopt(self, model: str, now: float) -> None:
        """A model that was already loaded when we looked."""
        assert self.phase is Phase.EMPTY
        self.owner = model
        self.on_loaded(now, protect=False)

    def begin_unload(self) -> None:
        assert self.phase is Phase.READY and not self.active[self.owner]
        self.phase = Phase.UNLOADING

    def abort_unload(self) -> None:
        self.phase = Phase.READY

    def on_unloaded(self) -> None:
        self.phase, self.owner, self.evict = Phase.EMPTY, None, False

    # The engine went away on its own. Its running requests end through their own connections.
    on_lost = on_unloaded

    # ---- policy

    def _rank(self, model: str, now: float):
        head = self.queues[model][0]
        p = self.policies[model]
        starved = now - head.arrival >= p.max_queue_wait_s
        # Among starved models the oldest wins whatever its priority: that is what bounds the wait.
        return (0, 0, head.seq) if starved else (1, -p.priority, head.seq)

    def _waiting(self, now: float, *, ready_only: bool = True) -> list[str]:
        """GPU models with queued requests, the next one to load first."""
        ms = [m for m, q in self.queues.items() if q and m not in self.cpu_models and m != self.owner
              and not (ready_only and self.cooldown.get(m, 0) > now)]
        return sorted(ms, key=lambda m: self._rank(m, now))

    def _gate(self, rival: str) -> tuple[float, str]:
        """When the owner must stop taking requests in favour of `rival`, and the rule that sets this time."""
        p, r = self.policies[self.owner], self.policies[rival]
        arrival = self.queues[rival][0].arrival
        at, why = arrival + p.grace_s, "grace"
        if r.priority < p.priority:
            at, why = max(at, arrival + r.max_queue_wait_s), "priority"
            if p.max_residency_s is not None:
                at = min(at, max(arrival + p.grace_s, self.ready_since + p.max_residency_s))
        if not self.queues[self.owner] and not self.active[self.owner] and self.last_busy + p.linger_s < at:
            at, why = self.last_busy + p.linger_s, "linger"
        return (self.protected_until, "residency") if self.protected_until > at else (at, why)

    def _batch(self) -> int:
        """How many of the owner's waiting requests belong to the batch it was loaded for."""
        return sum(j.seq <= self.batch_seq for j in self.queues[self.owner])

    def _closing(self, now: float) -> tuple[float | None, str] | None:
        """When the owner stops taking requests, and why. None: no rival. A time of None: once its batch is done."""
        rivals = self._waiting(now)
        if not rivals:
            return None
        if self._batch():
            p = self.policies[self.owner]
            if self.served == 0:
                return None, "batch"
            gates = [self._gate(m) for m in rivals if self.policies[m].priority > p.priority]
            if p.max_residency_s is not None:
                gates.append((max(self.protected_until, self.ready_since + p.max_residency_s), "batch"))
            return min(gates, default=(None, "batch"))
        return min(self._gate(m) for m in rivals)

    def decide(self, now: float) -> Decision:
        d = Decision()
        wake: list[float] = []

        if self.held:
            d.hold, d.draining = self.held, self.phase is Phase.READY
            d.unload = self.phase is Phase.READY and self.evict and not self.active[self.owner]
            return d

        for m in self.cpu_models:
            free = self.policies[m].max_concurrent - len(self.active[m])
            d.start += self.queues[m][:max(0, free)]

        cooling = [t for m, t in self.cooldown.items() if t > now and self.queues[m]]
        wake += cooling

        if self.phase is Phase.EMPTY:
            waiting = self._waiting(now)
            if self.paused:
                d.hold = "paused"
            elif self.manual:
                d.load = self.manual
            elif waiting:
                d.load = waiting[0]
            elif cooling:
                d.hold, d.hold_until = "cooldown", min(cooling)
        elif self.phase is Phase.LOADING:
            d.hold = "loading"
        elif self.phase is Phase.UNLOADING:
            d.hold = "unloading"
        else:
            self._decide_ready(now, d, wake)
        d.wake_at = min(wake, default=None)
        return d

    def _decide_ready(self, now: float, d: Decision, wake: list[float]) -> None:
        owner, p = self.owner, self.policies[self.owner]
        queue, active = self.queues[owner], self.active[owner]
        close = False
        if self.paused or self.evict or (self.manual and self.manual != owner):
            close, d.hold = True, "paused" if self.paused else "manual"
        else:
            closing = self._closing(now)
            if closing:
                at, why = closing
                if at is not None and now >= at:
                    close, d.hold = True, "draining"
                else:
                    d.hold, d.hold_until = why, at
                    if at is not None:
                        wake.append(at)
        if close:
            d.draining = True
            d.unload = not active
            return
        room = p.max_concurrent - len(active)
        d.start += queue[:max(0, room)]
        if not d.hold and p.idle_unload_s and not queue and not active:
            at = self.last_busy + p.idle_unload_s
            if now >= at:
                d.unload = True
            else:
                wake.append(at)

    def start(self, job: Job, now: float) -> None:
        self.queues[job.model].remove(job)
        self.active[job.model].add(job)
        job.started = now
        if job.model == self.owner:
            self.served += 1
            self.last_busy = now

    # ---- for people

    def idle_unload_at(self) -> float | None:
        """When the owner will be unloaded if nothing arrives."""
        if self.phase is not Phase.READY or self.paused:
            return None
        s = self.policies[self.owner].idle_unload_s
        if not s or self.queues[self.owner] or self.active[self.owner] or self._waiting(0, ready_only=False):
            return None
        return self.last_busy + s

    def forecast(self, now: float, duration: Callable[[str], float | None],
                 load_time: Callable[[str], float | None]) -> list[Turn]:
        """The waiting requests in the order they are expected to run, one Turn per stretch of GPU ownership.

        An estimate for the dashboard: it assumes no new arrivals and average durations."""
        turns: list[Turn] = []
        queues = {m: list(q) for m, q in self.queues.items() if q and m not in self.cpu_models}
        t: float | None = 0.0

        def run(model: str, jobs: list[Job], start: float | None) -> float | None:
            d = duration(model)
            if start is None or d is None:
                return None
            return start + d * -(-len(jobs) // self.policies[model].max_concurrent)

        if self.owner and self.phase in (Phase.READY, Phase.LOADING):
            o, p, d = self.owner, self.policies[self.owner], duration(self.owner)
            if self.phase is Phase.LOADING:
                left = load_time(o)
                t = None if left is None else max(0.0, left - (now - self.load_began))
            elif self.active[o]:
                rest = [max(0.0, d - (now - j.started)) for j in self.active[o]] if d is not None else None
                t = (min(rest) if len(rest) >= p.max_concurrent else 0.0) if rest is not None else None
            mine = queues.pop(o, [])
            gate = None
            if self.phase is Phase.LOADING:
                fits = len(mine)                       # all of them are the batch this load is for
            else:
                fits, batch = len(mine), self._batch()
                if self.paused or self.evict or (self.manual and self.manual != o):
                    gate, batch = 0.0, 0
                elif closing := self._closing(now):
                    at = closing[0]
                    if at is None:                     # after the batch the ordinary gate applies
                        at = min(self._gate(m)[0] for m in self._waiting(now))
                    else:
                        batch = min(batch, self.served == 0)
                    gate = at - now
                if gate is not None:
                    soon = 0
                    if gate > 0:
                        soon = len(mine) if not d or t is None else \
                            sum(t + d * (i // p.max_concurrent) < gate for i in range(len(mine)))
                    fits = max(soon, batch)
            now_jobs, later = mine[:fits], mine[fits:]
            if now_jobs:
                turns.append(Turn(o, now_jobs, t, self.phase is Phase.LOADING))
                t = run(o, now_jobs, t)
            if later:
                queues[o] = later
            if gate is not None and t is not None:
                t = max(t, gate)

        def order(m: str):
            return (m == self.owner, m != self.manual, self._rank(m, now) if m != self.owner else ())

        for m in sorted(queues, key=order):
            lt = load_time(m)
            t = None if t is None or lt is None else t + lt
            turns.append(Turn(m, queues[m], t, True))
            t = run(m, queues[m], t)
        return turns
