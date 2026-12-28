"""The policy on a virtual clock."""

import random

import pytest

from inferry.config import Policy
from inferry.scheduler import Job, Phase, Scheduler


class Sim:
    """Drives a Scheduler the way the runtime does, with fixed load times and scripted requests."""

    def __init__(self, load_s=20.0, unload_s=2.0, cpu=(), **policies):
        self.s = Scheduler(policies, cpu)
        self.t, self.load_s, self.unload_s = 0.0, load_s, unload_s
        self.pending: list[tuple[float, int, object]] = []
        self.n = 0
        self.log: list[tuple[float, str, str]] = []
        self.jobs: list[Job] = []

    def at(self, t, fn):
        self.n += 1
        self.pending.append((t, self.n, fn))

    def request(self, t, model, run_s=5.0):
        self.n += 1
        job = Job(f"{model}#{self.n}", model, t, {"run": run_s})
        self.jobs.append(job)
        self.at(t, lambda: self.s.submit(job))
        return job

    def cancel(self, t, job):
        self.at(t, lambda: self.s.cancel(job))

    def _finish(self, job):
        self.s.finish(job, self.t)
        job.meta["done"] = self.t

    def _loaded(self):
        self.s.on_loaded(self.t)
        self.log.append((self.t, "ready", self.s.owner))

    def step(self):
        while True:
            d = self.s.decide(self.t)
            for j in d.start:
                assert j.model in self.s.cpu_models or (self.s.phase is Phase.READY and self.s.owner == j.model)
                self.s.start(j, self.t)
                self.log.append((self.t, "start", j.id))
                self.at(self.t + j.meta["run"], lambda j=j: self._finish(j))
            for m, a in self.s.active.items():
                assert len(a) <= self.s.policies[m].max_concurrent
            if d.load:
                assert self.s.phase is Phase.EMPTY
                self.s.begin_load(d.load, self.t)
                self.log.append((self.t, "load", d.load))
                self.at(self.t + self.load_s, self._loaded)
                continue
            if d.unload:
                assert not self.s.active[self.s.owner]
                self.log.append((self.t, "unload", self.s.owner))
                self.s.begin_unload()
                self.at(self.t + self.unload_s, self.s.on_unloaded)
                continue
            return d.wake_at

    def run(self, until=100_000.0):
        while True:
            wake = self.step()
            times = [p[0] for p in self.pending] + ([wake] if wake is not None else [])
            if not times or min(times) > until:
                self.t = until
                return self
            nxt = min(times)
            assert nxt >= self.t
            self.t = nxt
            due = sorted((p for p in self.pending if p[0] <= nxt), key=lambda p: p[:2])
            self.pending = [p for p in self.pending if p[0] > nxt]
            for _, _, fn in due:
                fn()

    def events(self, kind):
        return [(t, x) for t, k, x in self.log if k == kind]


def P(**kw):
    return Policy(**{"idle_unload_s": None, **kw})


def ready(sim, model):
    """Start with `model` loaded long ago, without protection."""
    sim.s.adopt(model, -1000.0)
    return sim


def test_first_request_loads_and_runs():
    sim = Sim(a=P())
    j = sim.request(0, "a")
    sim.run()
    assert sim.events("load") == [(0, "a")] and j.started == 20


def test_same_model_is_fifo_and_respects_concurrency():
    sim = ready(Sim(a=P(max_concurrent=2)), "a")
    js = [sim.request(i * 0.1, "a", 5) for i in range(4)]
    sim.run()
    assert [j.started for j in js] == [0, 0.1, 5, 5.1]
    assert not sim.events("load")


def test_idle_unload_after_ten_minutes_and_timer_restarts():
    sim = ready(Sim(a=P(idle_unload_s=600)), "a")
    sim.s.last_busy = 0
    sim.request(500, "a", 5)
    sim.run()
    assert sim.events("unload") == [(1105, "a")]
    assert sim.s.phase is Phase.EMPTY


def test_idle_unload_counts_from_the_end_of_a_long_request():
    sim = ready(Sim(a=P(idle_unload_s=600)), "a")
    sim.s.last_busy = 0
    sim.request(0, "a", 5000)
    sim.run()
    assert sim.events("unload") == [(5600, "a")]


def test_grace_starts_at_the_first_rival_and_never_interrupts():
    sim = ready(Sim(a=P(), b=P(priority=100)), "a")
    sim.request(0, "a", 4)
    sim.request(0, "b")
    a2 = sim.request(3, "a", 9)      # inside grace: runs 4..13
    sim.request(8, "b")              # does not restart the timer
    a3 = sim.request(9.9, "a", 1)    # inside grace, but no free slot before the gate closes
    sim.run()
    assert a2.started == 4
    assert sim.events("unload")[0] == (13, "a")
    assert a3.started > 13


def test_gate_boundary_is_exact():
    sim = ready(Sim(a=P(max_concurrent=3), b=P()), "a")
    sim.request(0, "a", 30)
    sim.request(0, "b")
    before, at = sim.request(9.999, "a", 1), sim.request(10, "a", 1)
    sim.run()
    assert before.started == 9.999 and at.started > 30


def test_idle_owner_hands_over_at_once():
    sim = ready(Sim(a=P(), b=P()), "a")
    sim.request(0, "b")
    sim.run()
    assert sim.events("unload")[0] == (0, "a")


def test_linger_keeps_the_owner_for_a_turn_by_turn_client():
    sim = ready(Sim(a=P(linger_s=10, grace_s=60), b=P()), "a")
    sim.request(0, "a", 5)
    sim.request(1, "b")
    a2 = sim.request(12, "a", 5)     # the agent's next turn, 7 s after the first ended
    sim.run()
    assert a2.started == 12 and sim.events("unload")[0] == (27, "a")


def test_residency_prevents_ping_pong():
    sim = Sim(a=P(min_residency_s=60), b=P(priority=100, min_residency_s=0))
    sim.request(0, "a", 1)
    sim.request(25, "b")
    sim.run()
    assert sim.events("unload")[0] == (80, "a")       # READY at 20, protected for 60


def test_cancelled_rival_reopens_the_owner():
    sim = ready(Sim(a=P(max_concurrent=2), b=P()), "a")
    sim.request(0, "a", 30)
    b = sim.request(0, "b")
    a2 = sim.request(12, "a", 1)     # refused: draining since 10
    sim.cancel(15, b)
    sim.run()
    assert a2.started == 15 and not sim.events("unload")


def test_low_priority_waits_for_idle_but_not_forever():
    sim = ready(Sim(hi=P(priority=100, max_queue_wait_s=1e9), lo=P(priority=10, max_queue_wait_s=120)), "hi")
    for i in range(100):
        sim.request(i * 5, "hi", 5)
    lo = sim.request(1, "lo")
    sim.run()
    assert sim.events("unload")[0] == (125, "hi")     # first end of a request after 1 + 120
    assert lo.started == 125 + 2 + 20


def test_max_residency_hands_over_to_lower_priority():
    sim = Sim(hi=P(priority=100, min_residency_s=0, max_residency_s=60), lo=P(priority=10, max_queue_wait_s=9999))
    for i in range(100):
        sim.request(i * 5, "hi", 5)
    sim.request(1, "lo")
    sim.run()
    assert sim.events("unload")[0] == (80, "hi")


def test_a_batch_is_served_whole_against_an_equal_rival():
    quick = dict(min_residency_s=0, grace_s=0, linger_s=0)
    sim = Sim(a=P(**quick), b=P(**quick))
    for i in range(30):
        sim.request(i * 0.1, "ab"[i % 2], 1)
    sim.run()
    assert len(sim.events("load")) == 2


def test_a_higher_priority_or_the_residency_limit_cuts_a_batch():
    for rival, extra in ((P(priority=100), {}), (P(), {"max_residency_s": 8})):
        sim = Sim(a=P(min_residency_s=0, grace_s=0, **extra), b=rival)
        for _ in range(20):
            sim.request(0, "a", 5)
        sim.request(21, "b")
        sim.run()
        assert sim.events("unload")[0] == ((25, "a") if not extra else (30, "a"))


def test_a_loaded_model_serves_at_least_one_request():
    sim = Sim(a=P(min_residency_s=0, grace_s=0, linger_s=0), b=P(priority=100, min_residency_s=0, grace_s=0))
    a = sim.request(0, "a", 5)
    sim.request(1, "b")
    sim.run()
    assert a.started == 20


def test_failed_load_cools_down_and_lets_others_go():
    s = Scheduler({"a": P(priority=100), "b": P()})
    s.submit(Job("1", "a", 0))
    s.submit(Job("2", "b", 0))
    assert s.decide(0).load == "a"
    s.begin_load("a", 0)
    s.on_load_failed(5, retry_in=30)
    assert s.decide(5).load == "b"
    s.cancel(s.queues["b"][0])
    d = s.decide(5)
    assert d.load is None and d.hold == "cooldown" and d.wake_at == 35
    assert s.decide(35).load == "a"


def test_pause_finishes_work_unloads_and_holds():
    sim = ready(Sim(a=P()), "a")
    a1, a2 = sim.request(0, "a", 10), sim.request(1, "a")
    sim.at(2, lambda: setattr(sim.s, "paused", True))
    sim.at(100, lambda: setattr(sim.s, "paused", False))
    sim.run()
    assert a1.meta["done"] == 10 and sim.events("unload")[0] == (10, "a")
    assert a2.started == 120


def test_manual_load_overrides_residency_but_not_running_work():
    sim = Sim(a=P(min_residency_s=500), b=P())
    sim.request(0, "a", 30)
    sim.at(25, lambda: setattr(sim.s, "manual", "b"))
    sim.run()
    assert sim.events("unload") == [(50, "a")] and sim.s.owner == "b"


def test_cpu_model_runs_beside_the_owner():
    sim = ready(Sim(cpu=["c"], a=P(), c=P()), "a")
    sim.request(0, "a", 50)
    c = sim.request(1, "c")
    sim.run()
    assert c.started == 1 and not sim.events("unload")


def test_requeue_keeps_the_original_place():
    s = Scheduler({"a": P()})
    s.adopt("a", 0)
    j1, j2 = Job("1", "a", 0), Job("2", "a", 1)
    s.submit(j1), s.submit(j2)
    s.start(j1, 1)
    s.requeue(j1)
    assert s.queues["a"] == [j1, j2] and not s.active["a"]


def test_forecast_order_and_estimates():
    s = Scheduler({"a": P(), "b": P(), "c": P(priority=90)})
    s.adopt("a", 0)
    s.served = 1
    a1 = Job("a1", "a", 0)
    for j in (a1, Job("a2", "a", 1), Job("b1", "b", 2), Job("c1", "c", 3)):
        s.submit(j)
    s.start(a1, 1)
    turns = s.forecast(4, lambda m: 6.0, lambda m: 20.0)
    assert [(t.model, [j.id for j in t.jobs]) for t in turns] == [("a", ["a2"]), ("c", ["c1"]), ("b", ["b1"])]
    assert turns[0].starts_in == 3 and turns[1].starts_in == 29 and turns[2].starts_in == 55
    assert s.forecast(4, lambda m: None, lambda m: 20.0)[1].starts_in is None


@pytest.mark.parametrize("seed", range(150))
def test_random_load_loses_nothing_and_starves_nobody(seed):
    rnd = random.Random(seed)
    models = {f"m{i}": P(priority=rnd.choice([10, 50, 50, 100]), max_concurrent=rnd.choice([1, 1, 3]),
                         grace_s=rnd.choice([0, 10]), min_residency_s=rnd.choice([0, 60, 300]),
                         linger_s=rnd.choice([0, 3, 10]), max_residency_s=rnd.choice([None, 60]),
                         max_queue_wait_s=120, idle_unload_s=rnd.choice([None, 600]))
              for i in range(rnd.randint(2, 4))}
    sim = Sim(load_s=rnd.choice([1, 20, 90]), **models)
    t, jobs = 0.0, []
    for _ in range(200):
        t += rnd.expovariate(1 / rnd.choice([0.5, 5, 60]))
        jobs.append(sim.request(t, rnd.choice(list(models)), rnd.uniform(0.1, 40)))
    gone = rnd.sample(jobs, 30)
    for j in gone:
        sim.cancel(j.arrival + rnd.uniform(0, 100), j)
    for _ in range(3):
        sim.at(rnd.uniform(0, t), lambda: setattr(sim.s, "manual", rnd.choice(list(models))))
    sim.run(until=1e7)
    for j in jobs:
        assert "done" in j.meta or (j in gone and j.started is None)
    for m in models:                                   # FIFO inside a model
        order = [x for _, x in sim.events("start") if x.startswith(m + "#")]
        assert order == sorted(order, key=lambda x: next(j.seq for j in jobs if j.id == x))
    for a, b in zip(sim.log, sim.log[1:]):             # never two loads without an unload between them
        assert not (a[1] == "ready" and b[1] == "load")
