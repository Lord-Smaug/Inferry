"""The whole gateway over real HTTP, against fake engines."""

import asyncio
import json
import sys
import textwrap
import tomllib
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp import web
from fakes import Card, FakeLlama, FakeStrata, FakeWhisper

from inferry import clients, config
from inferry.access import Guesses
from inferry.api import Exchange, create_app
from inferry.engines import create
from inferry.forms import Field, Form
from inferry.hardware import Hardware
from inferry.runtime import Runtime, exposed
from inferry.scheduler import Phase
from inferry.services import Service
from inferry.store import Store
from inferry.usage import UsageReader

FAST = {"grace_s": 0.1, "min_residency_s": 0, "linger_s": 0.05, "max_queue_wait_s": 5, "idle_unload_s": None}


class NoGpu(Hardware):
    free = None

    def __init__(self):
        super().__init__(gpu_index=99)
        self._gpu = None

    def free_vram_mib(self):
        return self.free


class Gate:
    def __init__(self, rt, url, http, strata, llama, whisper, card, raw):
        self.keys = {}
        self.raw = raw                                 # the config as written, to change and reload
        self.rt, self.url, self.http, self.card = rt, url, http, card
        self.strata, self.llama, self.whisper = strata, llama, whisper

    async def chat(self, model, **body):
        async with self.http.post(self.url + "/v1/chat/completions", json={"model": model, **body}) as r:
            text = await r.text()
            return r.status, (text if body.get("stream") else json.loads(text))

    async def hear(self, path="transcriptions", file=b"RIFF\0\xff", filename="note.wav", **fields):
        form = aiohttp.FormData(fields, default_to_multipart=True)
        if file is not None:
            form.add_field("file", file, filename=filename, content_type="audio/wav")
        async with self.http.post(f"{self.url}/v1/audio/{path}", data=form) as r:
            text = await r.text()
            return r.status, text if r.content_type == "text/event-stream" else json.loads(text)

    async def post(self, path, **kw):
        async with self.http.post(self.url + path, json={}, **kw) as r:
            return r.status

    def reload(self, change):
        change(self.raw)
        self.rt.reload(config.parse(self.raw, self.keys))

    def told(self, kind):
        return [e["text"] for e in self.rt.store.events() if e["kind"] == kind]

    async def until(self, cond, timeout=5):
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.01)


@asynccontextmanager
async def gateway(sched=None, server=None, models=None, prepare=None, stuck=None, engine_keys=None):
    card = Card()
    strata, llama = await FakeStrata(card).up(), await FakeLlama(card, "coder", "tiny").up()
    whisper = await FakeWhisper(card, "whisper").up()
    if prepare:
        prepare(strata, llama)
    extra = models or {}
    raw = {
        "server": {"port": 1, **(server or {})}, "scheduler": {**FAST, **(sched or {})}, "default_model": "flash",
        "backends": {"s": {"type": "strata", "url": strata.url}, "l": {"type": "llamacpp", "url": llama.url},
                     "w": {"type": "faster-whisper", "url": whisper.url}},
        "models": [{"id": "flash", "backend": "s", "aliases": ["gpt-4"], **extra.get("flash", {})},
                   {"id": "coder", "backend": "l", **extra.get("coder", {})},
                   {"id": "tiny", "backend": "l", **extra.get("tiny", {})},
                   {"id": "whisper", "backend": "w", "upstream": "large", "aliases": ["whisper-1"]}]}
    if stuck is not None:
        for b in raw["backends"].values():
            b["stuck_timeout_s"] = stuck
    for b, name in (engine_keys or {}).items():
        raw["backends"][b]["api_key_env"] = name
    rt = Runtime(config.parse(raw, {"K_S": "strata-key", "K_L": "llama-key", "K_OLD": "old-key"}), Store(":memory:"), NoGpu())
    rt.POLL_S, rt.BUSY_RETRY_S, rt.BARRIER_RETRY_S = 0.05, 0.05, 0.05
    runner = web.AppRunner(create_app(rt), handler_cancellation=True, shutdown_timeout=1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    async with aiohttp.ClientSession() as http:
        g = Gate(rt, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", http, strata, llama, whisper,
                 card, raw)
        try:
            yield g
            assert card.most <= 1, card.log
        finally:
            await runner.cleanup()
            await strata.down()
            await llama.down()
            await whisper.down()


def scenario(**kw):
    """Run an async test inside its own gateway."""
    def wrap(fn):
        def test():
            async def go():
                async with asyncio.timeout(30), gateway(**kw) as g:
                    await fn(g)
            asyncio.run(go())
        test.__name__ = fn.__name__
        return test
    return wrap


@scenario()
async def test_a_mixed_burst_is_answered_without_errors_and_with_few_switches(g):
    names = ["flash", "coder", "tiny", "gpt-4"] * 6
    answers = await asyncio.gather(*(g.chat(n, stream=i % 2 == 0) for i, n in enumerate(names)))
    assert [s for s, _ in answers] == [200] * 24
    loads = [m for what, m in g.card.log if what == "load"]
    assert sorted(set(loads)) == ["coder", "flash", "tiny"] and len(loads) <= 6
    assert {b["model"] for b in g.strata.seen} == {"flash"}        # the alias became the engine's own name


@scenario()
async def test_stream_passes_through_and_is_measured(g):
    status, text = await g.chat("flash", stream=True, n_tokens=4)
    assert status == 200 and text.count('"content"') == 4 and text.endswith("data: [DONE]\n\n")
    r = g.rt.store.requests()[0]
    assert (r["prompt_tokens"], r["cached_tokens"], r["output_tokens"], r["outcome"]) == (7, 2, 4, "ok")
    assert r["ttft_s"] > 0 and r["tok_s"] > 0


@scenario(sched={"idle_unload_s": 0.3})
async def test_idle_model_is_unloaded_and_comes_back(g):
    await g.chat("flash")
    await g.until(lambda: not g.card.held)
    assert (await g.chat("flash"))[0] == 200


@scenario(server={"stream_keepalive_s": 0.05})
async def test_waiting_stream_is_kept_alive_with_comments(g):
    g.strata.load_s = 0.4
    status, text = await g.chat("flash", stream=True)
    assert status == 200 and text.startswith(": waiting\n\n") and "[DONE]" in text


@scenario()
async def test_a_queued_stream_gets_its_headers_long_before_the_keepalive(g):
    g.strata.load_s = 2
    async with asyncio.timeout(1.7), g.http.post(g.url + "/v1/chat/completions",
                                                 json={"model": "flash", "stream": True}) as r:
        assert r.status == 200 and await r.content.readline() == b": waiting\n"
        assert not g.strata.loaded


@scenario(server={"stream_keepalive_s": 0.05, "json_keepalive": True})
async def test_waiting_json_is_kept_alive_with_blanks(g):
    g.strata.load_s = 0.4
    async with g.http.post(g.url + "/v1/chat/completions", json={"model": "flash"}) as r:
        text = await r.text()
    assert text.startswith("  ") and json.loads(text)["choices"]


@scenario()
async def test_running_request_survives_a_rival(g):
    slow = asyncio.create_task(g.chat("flash", stream=True, n_tokens=60))
    await g.until(lambda: g.strata.busy)
    assert (await g.chat("coder"))[0] == 200
    status, text = await slow
    assert status == 200 and text.count('"content"') == 60 and g.strata.cut == 0


@scenario()
async def test_client_leaving_the_queue_leaves_no_trace(g):
    slow = asyncio.create_task(g.chat("flash", n_tokens=40))
    await g.until(lambda: g.strata.busy)
    waiting = asyncio.create_task(g.chat("coder"))
    await g.until(lambda: g.rt.sched.queues["coder"])
    waiting.cancel()
    await g.until(lambda: not g.rt.sched.queues["coder"])
    await slow
    assert "coder" not in [m for _, m in g.card.log]


@scenario()
async def test_client_leaving_mid_answer_stops_the_engine_and_frees_the_slot(g):
    t = asyncio.create_task(g.chat("flash", stream=True, n_tokens=5000))
    await g.until(lambda: g.strata.busy)
    t.cancel()
    await g.until(lambda: g.strata.cut == 1 and not g.rt.sched.active["flash"])
    assert (await g.chat("coder"))[0] == 200


@scenario()
async def test_client_leaving_just_as_the_answer_begins_stops_the_engine(g):
    patiently = Exchange._patiently

    async def cancelled_too_late(self, awaitable, first=None):
        got = await patiently(self, awaitable, first)
        if isinstance(got, aiohttp.ClientResponse):       # the answer is here, and so is the cancellation
            raise asyncio.CancelledError
        return got
    Exchange._patiently = cancelled_too_late
    try:
        with pytest.raises(aiohttp.ClientError):
            await g.chat("flash", stream=True, n_tokens=5000)
        await g.until(lambda: g.strata.cut == 1 and not g.rt.sched.active["flash"])
    finally:
        Exchange._patiently = patiently


@scenario()
async def test_failed_load_is_retried_and_the_client_sees_no_error(g):
    g.strata.fail_load = 1
    t = asyncio.create_task(g.chat("flash"))
    await g.until(lambda: "flash" in g.rt.sched.cooldown)
    g.rt.sched.cooldown["flash"] = 0
    g.rt.wake()
    assert (await t)[0] == 200


@scenario()
async def test_model_that_never_loads_fails_its_requests_and_only_them(g):
    g.llama.fail_load = 99

    async def hurry():
        while True:
            g.rt.sched.cooldown = dict.fromkeys(g.rt.sched.cooldown, 0)
            g.rt.wake()
            await asyncio.sleep(0.02)
    h = asyncio.create_task(hurry())
    bad, good = await asyncio.gather(g.chat("coder"), g.chat("flash"))
    h.cancel()
    assert bad[0] == 503 and bad[1]["error"]["code"] == "model_load_failed" and good[0] == 200


@scenario()
async def test_engine_restart_under_a_waiting_request(g):
    await g.chat("flash")
    port = g.strata.port
    await g.strata.down()
    g.card.held.clear()
    t = asyncio.create_task(g.chat("flash"))
    await asyncio.sleep(0.1)
    g.strata.loaded = False
    await g.strata.up(port)
    await g.until(lambda: "flash" in g.rt.sched.cooldown or t.done())
    g.rt.sched.cooldown.clear()
    g.rt.wake()
    assert (await t)[0] == 200


@scenario(prepare=lambda s, l: (setattr(s, "loaded", True), s.card.take("flash")))
async def test_adopts_what_is_already_loaded(g):
    assert g.rt.sched.owner == "flash" and g.rt.sched.phase is Phase.READY
    assert (await g.chat("flash"))[0] == 200 and g.card.log == [("load", "flash")]


@scenario()
async def test_never_loads_beside_a_model_loaded_behind_our_back(g):
    g.rt.POLL_S = 1000                                       # the monitor does not notice; the barrier must
    await asyncio.sleep(0.1)
    async with g.http.post(g.strata.url + "/v1/chat/completions", json={"n_tokens": 30}) as r:
        assert (await g.chat("coder"))[0] == 200
        assert r.status == 200
    assert g.card.log[:3] == [("load", "flash"), ("unload", "flash"), ("load", "coder")]


@scenario()
async def test_unload_waits_for_direct_traffic(g):
    await g.chat("flash")
    direct = asyncio.create_task(g.http.post(g.strata.url + "/v1/chat/completions", json={"n_tokens": 60}))
    await g.until(lambda: g.strata.busy)
    assert (await g.chat("coder"))[0] == 200
    assert (await direct).status == 200 and g.strata.cut == 0


@scenario(sched={"idle_unload_s": 0.4})
async def test_direct_traffic_postpones_the_idle_unload(g):
    await g.chat("flash")
    async with g.http.post(g.strata.url + "/v1/chat/completions", json={"n_tokens": 100}) as r:   # one second
        assert r.status == 200 and g.card.held == {"flash"}
    await g.until(lambda: not g.card.held)


@scenario()
async def test_a_refused_unload_blocks_the_next_load_and_is_told_once(g):
    await g.chat("flash")
    g.strata.refuse = True
    t = asyncio.create_task(g.chat("coder"))
    await asyncio.sleep(0.5)
    assert g.card.held == {"flash"} and not t.done() and g.rt.problem
    assert sum(e["kind"] == "unload_failed" for e in g.rt.store.events()) == 1
    g.strata.refuse = False
    assert (await t)[0] == 200


@scenario()
async def test_pause_gives_the_gpu_back_and_keeps_requests_waiting(g):
    await g.chat("flash")
    assert await g.post("/api/pause") == 200
    await g.until(lambda: not g.card.held)
    t = asyncio.create_task(g.chat("flash"))
    await asyncio.sleep(0.2)
    assert not t.done() and not g.card.held
    assert await g.post("/api/models/flash/load") == 409
    await g.post("/api/resume")
    assert (await t)[0] == 200


@scenario()
async def test_operator_cancels_waiting_and_running(g):
    run = asyncio.create_task(g.chat("flash", stream=True, n_tokens=5000))
    await g.until(lambda: g.strata.busy)
    wait = asyncio.create_task(g.chat("flash"))
    await g.until(lambda: g.rt.sched.queues["flash"])
    async with g.http.get(g.url + "/api/state") as r:
        s = await r.json()
    assert await g.post(f"/api/requests/{s['turns'][0]['jobs'][0]['id']}/cancel") == 200
    status, body = await wait
    assert status == 400 and body["error"]["code"] == "cancelled_by_operator"
    assert await g.post(f"/api/requests/{s['running'][0]['id']}/cancel") == 200
    assert "cancelled_by_operator" in (await run)[1]
    await g.until(lambda: not g.rt.sched.active["flash"])
    assert await g.post("/api/requests/nope/cancel") == 404


@scenario()
async def test_manual_load_and_unload(g):
    assert await g.post("/api/models/coder/load") == 200
    await g.until(lambda: g.card.held == {"coder"} and g.rt.sched.phase is Phase.READY)
    assert await g.post("/api/models/coder/unload") == 200
    await g.until(lambda: not g.card.held)
    assert await g.post("/api/models/coder/unload") == 409


@scenario()
async def test_engine_errors_reach_the_client_unchanged(g):
    status, body = await g.chat("flash", bad=True)
    assert status == 400 and body["error"]["message"] == "context too long"
    status, text = await g.chat("flash", bad=True, stream=True)
    assert status == 400


@scenario(server={"stream_keepalive_s": 0.05})
async def test_engine_error_after_the_headers_is_told_in_the_stream(g):
    g.strata.load_s = 0.3
    status, text = await g.chat("flash", bad=True, stream=True)
    assert status == 200 and '"context too long"' in text and text.endswith("data: [DONE]\n\n")


@scenario()
async def test_engine_breaking_off_is_an_error_not_a_quiet_end(g):
    _, text = await g.chat("flash", stream=True, n_tokens=9, die_at=3)
    assert "engine_disconnected" in text
    assert g.rt.store.requests()[0]["outcome"] == "error"


@scenario(server={"queue_timeout_s": 0.2})
async def test_queue_timeout_when_configured(g):
    g.strata.load_s = 1
    assert (await g.chat("flash"))[0] == 504


@scenario(models={"flash": {"min_free_vram_mib": 9000}})
async def test_waits_for_vram_held_by_other_programs(g):
    g.rt.hw.free = 4000
    t = asyncio.create_task(g.chat("flash"))
    await g.until(lambda: g.rt.problem)
    assert not g.card.held
    g.rt.hw.free = 12000
    assert (await t)[0] == 200


@scenario()
async def test_a_recording_takes_its_turn_on_the_gpu(g):
    answers = await asyncio.gather(g.chat("flash"), g.hear(model="whisper-1", language="ru", filename="mémo ☕.wav"),
                                   g.chat("coder"))
    assert [s for s, _ in answers] == [200] * 3 and answers[1][1]["text"] == "hi"
    seen = g.whisper.seen[0]
    assert seen["path"] == "audio/transcriptions" and seen["model"] == "large" and seen["language"] == "ru"
    assert seen["file"] == ("audio.wav", "audio/wav", b"RIFF\0\xff")     # the bytes arrive as they were sent


@scenario(server={"stream_keepalive_s": 0.02})
async def test_a_streamed_transcription(g):
    g.strata.tokens = 20
    first = asyncio.create_task(g.chat("flash"))
    await g.until(lambda: g.strata.busy)
    status, text = await g.hear(stream="true")            # no model named: the speech model, not default_model
    assert status == 200 and text.startswith(": waiting") and "transcript.text.done" in text
    await first


@scenario()
async def test_progress_of_a_transcription_and_its_cancel(g):
    g.whisper.tokens = 1000
    task = asyncio.create_task(g.hear())
    await g.until(lambda: g.rt.live.state == "transcribing")
    assert (g.rt.live.audio_total, g.rt.live.audio_done) == (60, 15)
    assert g.rt.cancel(next(iter(g.rt.jobs)))
    assert (await task)[0] == 400
    await g.until(lambda: g.whisper.cut == 1)


@scenario(server={"max_body_mib": 1})
async def test_audio_mistakes_are_told_without_touching_the_gpu(g):
    assert (await g.hear(model="flash"))[0] == 400
    assert (await g.chat("whisper"))[0] == 400
    assert (await g.hear(file=None, model="whisper"))[1]["error"]["code"] == "file_required"
    assert (await g.hear(file=b"0" * (2 << 20)))[0] == 413
    async with g.http.post(g.url + "/v1/audio/transcriptions", json={}) as r:
        assert r.status == 415
    async with g.http.post(g.url + "/v1/audio/transcriptions", data=b"junk",
                           headers={"Content-Type": "multipart/form-data"}) as r:
        assert r.status == 400
    assert g.card.log == []


def test_whispercpp_gets_the_options_it_needs():
    engine = create(config.BackendConfig("w", "whispercpp", "http://x"), None)
    form = Form((Field("file", b"x", "a.wav"),))
    path, sent = engine.audio_request("audio/translations", form)
    assert path == "audio/transcriptions" and sent.get("language") == "auto" and sent.get("translate") == "true"
    assert engine.audio_request("audio/transcriptions", form.with_value("language", "ru"))[1].get("language") == "ru"


# ---- a new config without a restart

@scenario()
async def test_reload_cuts_nothing_and_keeps_the_queue(g):
    slow = asyncio.create_task(g.chat("flash", stream=True, n_tokens=40))
    await g.until(lambda: g.strata.busy)
    waiting = [asyncio.create_task(g.chat("coder")), asyncio.create_task(g.chat("flash"))]
    await g.until(lambda: g.rt.sched.queues["coder"] and g.rt.sched.queues["flash"])
    g.reload(lambda raw: raw["models"][1].update(aliases=["fresh"], priority=70))
    assert (await g.chat("fresh"))[0] == 404              # not in force while a request runs
    status, text = await slow
    assert status == 200 and text.count('"content"') == 40 and g.strata.cut == 0
    assert [(await t)[0] for t in waiting] == [200, 200]
    assert (await g.chat("fresh"))[0] == 200 and g.rt.sched.policies["coder"].priority == 70


@scenario()
async def test_reload_leaves_the_loaded_model_in_memory(g):
    await g.chat("flash")
    g.reload(lambda raw: raw["models"][0].update(name="Flash", idle_unload_s=500))
    await g.until(lambda: g.rt.cfg.models["flash"].name == "Flash")
    assert (await g.chat("flash"))[0] == 200 and g.card.log == [("load", "flash")]


@scenario()
async def test_reload_removes_and_adds_models(g):
    slow = asyncio.create_task(g.chat("flash", n_tokens=30))
    await g.until(lambda: g.strata.busy)
    orphan = asyncio.create_task(g.chat("tiny"))
    await g.until(lambda: g.rt.sched.queues["tiny"])

    def change(raw):
        raw["models"][2] = {"id": "small", "backend": "l", "upstream": "tiny"}
    g.reload(change)
    status, body = await orphan
    assert status == 404 and "removed from the configuration" in body["error"]["message"]
    assert (await slow)[0] == 200 and (await g.chat("small"))[0] == 200
    await g.until(lambda: "small" in g.rt.status)


@scenario()
async def test_reload_unloads_a_model_that_is_gone_or_served_differently(g):
    await g.chat("flash")
    g.reload(lambda raw: raw.update(models=raw["models"][1:], default_model="coder"))
    await g.until(lambda: "flash" not in g.rt.cfg.models)
    assert not g.card.held and "s" in g.rt.engines
    await g.chat("coder")
    g.reload(lambda raw: raw["models"][0].update(upstream="tiny"))
    await g.until(lambda: g.rt.cfg.models["coder"].upstream == "tiny")
    assert not g.card.held and (await g.chat("coder"))[0] == 200 and g.card.held == {"tiny"}


@scenario()
async def test_reload_names_what_needs_a_restart(g):
    g.reload(lambda raw: raw["server"].update(port=2, queue_timeout_s=9))
    await g.until(lambda: g.rt.cfg.server.queue_timeout_s == 9)
    assert g.rt.cfg.server.port == 1 and any("port" in t for t in g.told("reload"))


# ---- engines that hang

@scenario(stuck=0.3)
async def test_a_hung_engine_does_not_keep_the_others_waiting_forever(g):
    await g.chat("flash")
    g.strata.silent = g.strata.refuse = True
    status, body = await g.chat("coder")
    assert status == 503 and body["error"]["code"] == "gpu_stuck" and "flash" not in g.rt.sched.queues["coder"]
    assert g.card.held == {"flash"}                       # and still nothing was loaded beside it
    assert (await g.chat("coder"))[0] == 503 and len(g.told("stuck")) == 1
    g.strata.silent = g.strata.refuse = False
    await g.until(lambda: g.told("recovered"))
    assert (await g.chat("coder"))[0] == 200


@scenario(stuck=0.3, prepare=lambda s, l: setattr(s, "silent", True))
async def test_an_engine_silent_from_the_start_is_named(g):
    status, body = await g.chat("coder")
    assert status == 503 and "flash" in body["error"]["message"]
    g.reload(lambda raw: raw.update(models=raw["models"][1:], default_model="coder"))      # the way out without a restart
    await g.until(lambda: "flash" not in g.rt.cfg.models)
    assert (await g.chat("coder"))[0] == 200


@scenario(stuck=0.3)
async def test_a_request_inside_a_hung_engine_is_given_up(g):
    for stream in (True, False):
        run = asyncio.create_task(g.chat("flash", stream=stream, n_tokens=1, wait=60))
        await g.until(lambda: g.strata.busy)
        await asyncio.sleep(0.5)
        assert not run.done()                              # slow, but the engine reports its state: not hung
        g.strata.silent = True
        _, answer = await run
        assert "engine_disconnected" in str(answer)
        g.strata.silent = False
        await g.until(lambda: not g.card.held)
    assert len(g.told("hung")) == 2 and (await g.chat("coder"))[0] == 200


@scenario(stuck=0.2)
async def test_a_paused_queue_waits_even_behind_a_hung_engine(g):
    await g.chat("flash")
    g.strata.silent = g.strata.refuse = True
    await g.post("/api/pause")
    t = asyncio.create_task(g.chat("coder"))
    await asyncio.sleep(0.6)
    assert not t.done()
    g.strata.silent = g.strata.refuse = False
    await g.post("/api/resume")
    assert (await t)[0] == 200


# ---- access

@scenario(server={"allowed_hosts": ["llm.example.org"]})
async def test_a_foreign_domain_pointed_at_us_is_refused(g):
    async def get(path, host):
        async with g.http.get(g.url + path, headers={"Host": host}) as r:
            return r.status
    evil = {"Host": "evil.example", "Origin": "http://evil.example"}
    assert await g.post("/api/pause", headers=evil) == 403 and not g.rt.sched.paused
    assert await get("/api/state", "evil.example:8080") == 403 and await get("/v1/models", "evil.example") == 403
    for host in ("localhost:1", "192.168.0.7:9000", "[::1]:9000", "inferry", "host.docker.internal", "box.local",
                 "LLM.example.org"):
        assert await get("/api/state", host) == 200, host
    assert await get("/health", "evil.example") == 200


@pytest.mark.parametrize("server, told", [
    ({}, None), ({"host": "localhost"}, None), ({"host": "::1"}, None),
    ({"host": "0.0.0.0"}, "use the models and control the GPU"),
    ({"host": "10.0.0.1", "admin_key_env": "B"}, "can use the models;"),
    ({"host": "0.0.0.0", "api_keys": {"a": "A"}}, None)])
def test_an_open_port_is_told(server, told):
    risk = exposed(config.ServerConfig(**server))
    assert (risk is None) if told is None else told in risk


@scenario()
async def test_bad_requests(g):
    assert (await g.chat("nope"))[0] == 404
    async with g.http.post(g.url + "/v1/chat/completions", data="{", headers={"Content-Type": "application/json"}) as r:
        assert r.status == 400
    async with g.http.post(g.url + "/v1/unload", json={}) as r:
        assert r.status == 404
    async with g.http.get(g.url + "/v1/models") as r:
        ids = [m["id"] for m in (await r.json())["data"]]
    assert ids == ["flash", "gpt-4", "coder", "tiny", "whisper", "whisper-1"]


@scenario()
async def test_refusals_before_the_queue_are_recorded_once(g):
    for _ in range(2):
        await g.chat("nope")
    async with g.http.post(g.url + "/chat/completions", json={"model": "flash"}) as r:
        assert r.status in (404, 405)
    await g.chat("flash", bad=True)                    # reached the engine: it is among the requests already
    told = [e["text"] for e in g.rt.store.events() if e["kind"] == "refused"]
    assert len(told) == 2 and "'nope' is not configured" in told[1] and "/chat/completions" in told[0]


async def raw(g, path, body=b"", method=b"POST", **headers):
    """A request with whatever bytes in its headers; returns the status."""
    r, w = await asyncio.open_connection("127.0.0.1", int(g.url.rsplit(":", 1)[1]))
    headers = {"Host": b"localhost", "Connection": b"close", "Content-Type": b"application/json",
               "Content-Length": b"%d" % len(body), **{k.replace("_", "-"): v for k, v in headers.items()}}
    w.write(b"%s %s HTTP/1.1\r\n" % (method, path) + b"".join(k.encode() + b": " + v + b"\r\n" for k, v in headers.items())
            + b"\r\n" + body)
    answer = await asyncio.wait_for(r.read(), 5)
    w.close()
    return int(answer.split(b" ", 2)[1])


@scenario()
async def test_broken_characters_from_a_client_do_not_hold_the_gpu(g):
    assert await raw(g, b"/v1/chat/completions", b'{"model": "flash"}', User_Agent=b"caf\xe9") == 200
    await g.until(lambda: not g.rt.sched.active["flash"])
    assert (await asyncio.wait_for(g.chat("coder"), 5))[0] == 200
    assert "caf" in g.rt.store.requests()[1]["client"]


@scenario()
async def test_a_history_that_cannot_be_written_stops_nothing(g):
    g.rt.store.db.execute("PRAGMA query_only = 1")     # like a full disk
    for model in ("flash", "coder", "flash"):
        assert (await asyncio.wait_for(g.chat(model), 5))[0] == 200


@scenario()
async def test_refusals_cannot_flood_the_history_or_forge_a_line(g):
    await raw(g, b"/a%0aERROR%20forged", method=b"GET")
    assert "\n" not in g.told("refused")[0] and "ERROR forged" in g.told("refused")[0]
    for i in range(60):
        assert await raw(g, b"/x%d" % i, method=b"GET") == 404
    told = g.rt.store._rows("SELECT text FROM events WHERE kind = 'refused'")
    assert len(told) == g.rt.MAX_REFUSALS + 1 and "not listed" in told[-1]["text"]


def test_old_events_give_way():
    store = Store(":memory:")
    store.MAX_EVENTS = 5
    for i in range(9):
        store.add_event("info", "x", str(i), None)
    store.prune()
    assert [e["text"] for e in store.events()] == list("87654")


def test_an_address_that_tries_out_keys_is_shut_out(monkeypatch):
    monkeypatch.setenv("K_A", "a" * 16)
    monkeypatch.setenv("K_B", "b" * 16)

    async def go():
        async with gateway(server={"api_keys": {"app": "K_A", "web": "K_B"}}) as g:
            async def get(key, path=b"/v1/models"):
                return await raw(g, path, method=b"GET", Authorization=b"Bearer " + key)
            assert await get(b"a" * 16) == 200
            for _ in range(30):                        # a client with an outdated key, or without one
                assert await get(b"old") == 401
                assert await raw(g, b"/v1/models", method=b"GET") == 401
            for i in range(9):                         # the dashboard's door counts too, and any bytes are a key
                assert await get(b"guess\xe9%d" % i, b"/api/state" if i % 2 else b"/v1/models") == 401
            assert await get(b"one more") == 429
            assert await get(b"b" * 16) == 429         # the right key: a guesser must not learn that
            assert await get(b"a" * 16) == 200         # used from here before
            assert await raw(g, b"/health", method=b"GET") == 200
            async with g.http.get(g.url + "/v1/models", headers={"X-Api-Key": "more"}) as r:
                assert 0 < int(r.headers["Retry-After"]) <= 600
            assert sum("wrong keys and is shut out" in t for t in g.told("refused")) == 1
    asyncio.run(go())


def test_guesses_are_counted_per_network_and_forgotten(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("inferry.access.time.monotonic", lambda: now[0])
    g, rule = Guesses(), config.KeyGuard(block_s=60)
    for i in range(10):
        assert g.check(rule, f"2001:db8::{i:x}", f"k{i}", False) == (None, i == 9)
    assert g.check(rule, "2001:db8::ffff", "right", True) == (61, False)
    assert g.check(rule, "2001:db8:0:1::1", "right", True) == (None, False)
    assert g.address("::ffff:10.0.0.1") == "10.0.0.1"
    now[0] += 60
    assert g.check(rule, "2001:db8::1", "right", True) == (None, False)
    assert g.check(rule, "2001:db8::1", "k", False) == (None, False)      # counted from the beginning
    for i in range(20):                                # nine in every window
        now[0] += 70
        assert g.check(rule, "10.0.0.1", f"k{i}", False) == (None, False)
    g.MAX_ADDRESSES = 3
    for i in range(9):
        g.check(rule, f"10.0.1.{i}", "x", False)
    assert len(g._tried) == 3


def test_the_guard_can_be_changed_and_turned_off():
    def tried(keys, **rule):
        g, rule = Guesses(), config.KeyGuard(**rule)
        g.check(rule, "10.0.0.1", "used", True)
        for k in keys:
            g.check(rule, "10.0.0.1", k, False)
        return [g.check(rule, "10.0.0.1", k, True)[0] is None for k in ("used", "right")]
    many, same = [f"k{i}" for i in range(50)], ["old"] * 50
    assert tried(many) == [True, False] and tried(same) == [True, True]
    assert tried(many[:3], max_wrong_keys=3) == [True, False] and tried(many[:2], max_wrong_keys=3) == [True, True]
    assert tried(same, count_repeats=True) == [True, False]
    assert tried(many, keep_used_keys=False) == [False, False]
    assert tried(many, max_wrong_keys=None) == tried(many, max_wrong_keys=0) == [True, True]


@scenario(server={"allowed_hosts": ["chat.example.org"]})
async def test_without_keys_web_pages_of_other_sites_cannot_use_the_models(g):
    form = b'--X\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\nRIFF\r\n--X--\r\n'

    async def hear(origin):
        return await raw(g, b"/v1/audio/transcriptions", form, Origin=origin, Content_Type=b"multipart/form-data; boundary=X")
    for origin in (b"https://evil.example", b"null", b"http://[bad"):
        assert await hear(origin) == 403
    assert g.rt.sched.owner is None
    for origin in (b"http://localhost:3000", b"https://chat.example.org", b"chrome-extension://abc", g.url.encode()):
        assert await hear(origin) == 200, origin


@scenario()
async def test_control_refuses_other_web_pages(g):
    assert await g.post("/api/pause", headers={"Origin": "http://evil.example"}) == 403
    async with g.http.post(g.url + "/api/pause", data="x") as r:
        assert r.status == 415
    assert await g.post("/api/pause", headers={"Origin": g.url}) == 200


def test_token_counts_from_llama_timings_and_anthropic_usage():
    r = UsageReader(True)
    r.feed(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\ndata: {"choices":[],"timings":{"prompt_n":5,"cache_n":18,'
           b'"predicted_n":10,"predicted_per_second":5.5}}\n\n')
    n = r.numbers(0)
    assert (n["prompt_tokens"], n["cached_tokens"], n["output_tokens"], n["tok_s"]) == (23, 18, 10, 5.5)
    r = UsageReader(False)
    r.feed(b'{"usage":{"cache_read_input_tokens":18,"input_tokens":5,"output_tokens":10}}')
    r.close()
    assert (r.prompt, r.cached, r.output) == (23, 18, 10)


def test_keys(monkeypatch):
    monkeypatch.setenv("K_CLIENT", "client-test-key-0123")
    monkeypatch.setenv("K_ADMIN", "admin-test-key-0123")

    async def go():
        async with gateway(server={"api_keys": {"opencode": "K_CLIENT"}, "admin_key_env": "K_ADMIN"}) as g:
            def h(k): return {"Authorization": f"Bearer {k}"}
            assert (await g.chat("flash"))[0] == 401
            async with g.http.post(g.url + "/v1/chat/completions", json={}, headers=h("client-test-key-0123")) as r:
                assert r.status == 200
                await r.read()
            await g.until(g.rt.store.requests)
            assert g.rt.store.requests()[0]["client"] == "Python · 127.0.0.1"
            assert await g.post("/api/pause", headers=h("client-test-key-0123")) == 401
            assert await g.post("/api/pause", headers=h("admin-test-key-0123")) == 200
    asyncio.run(go())


def test_one_client_key_protects_the_dashboard_too(monkeypatch):
    monkeypatch.setenv("K_CLIENT", "client-test-key-0123")

    async def go():
        async with gateway(server={"api_keys": {"all": "K_CLIENT"}}) as g:
            async with g.http.get(g.url + "/api/state") as r:
                assert r.status == 401
            for path in ("/api/state", "/metrics", "/v1/models"):
                async with g.http.get(g.url + path, headers={"X-Api-Key": "client-test-key-0123"}) as r:
                    assert r.status == 200
    asyncio.run(go())


def locked(strata, llama):
    strata.key, llama.key = "strata-key", "llama-key"


@scenario(engine_keys={"s": "K_S", "l": "K_L"}, prepare=locked)
async def test_engines_behind_their_own_keys(g):
    answers = await asyncio.gather(g.chat("flash"), g.chat("coder"), g.chat("flash", stream=True), g.chat("tiny"))
    assert [s for s, _ in answers] == [200] * 4
    await g.until(lambda: not g.rt.faults)


def locked_and_loaded(strata, llama):
    locked(strata, llama)
    llama.state["tiny"] = {"value": "loaded"}
    llama.card.take("tiny")


@scenario(engine_keys={"s": "K_S", "l": "K_OLD"}, prepare=locked_and_loaded)
async def test_a_refused_key_is_not_taken_for_a_free_gpu(g):
    status, body = await g.chat("flash")               # "tiny" holds the GPU, but its engine does not tell us
    assert status == 503 and "does not accept the key from K_OLD" in body["error"]["message"]
    assert g.card.held == {"tiny"} and (await g.chat("coder"))[0] == 503
    g.keys = {"K_S": "strata-key", "K_L": "llama-key"}
    g.reload(lambda raw: raw["backends"]["l"].update(api_key_env="K_L"))
    await g.until(lambda: g.rt.cfg.backends["l"].api_key == "llama-key")
    assert (await g.chat("flash"))[0] == 200 and g.card.held == {"flash"}


@scenario(engine_keys={"s": "K_S"}, prepare=lambda s, l: setattr(s, "key", "strata-key"))
async def test_a_new_engine_key_is_taken_over_by_a_reload(g):
    await g.chat("flash")
    g.strata.key = "rotated"
    status, body = await g.chat("flash")
    assert status in (502, 503) and "K_S" in body["error"]["message"]     # not a 401: the client's key is fine
    g.keys = {"K_S": "rotated"}
    g.reload(lambda raw: None)
    await g.until(lambda: g.rt.cfg.backends["s"].api_key == "rotated")
    assert (await g.chat("flash"))[0] == 200 and (await g.chat("coder"))[0] == 200


@scenario(prepare=lambda s, l: setattr(s, "key", "x"))
async def test_an_engine_that_wants_a_key_we_do_not_have(g):
    status, body = await g.chat("flash")
    assert status == 503 and "set api_key_env for the backend s" in body["error"]["message"]


def test_the_keys_file(tmp_path, monkeypatch, caplog):
    file, keys = tmp_path / "config.yaml", tmp_path / "keys.env"
    file.write_text(json.dumps({
        "server": {"api_keys": {"app": "K_APP"}, "admin_key_env": "K_ADMIN"},
        "backends": {"s": {"type": "strata", "url": "http://x", "api_key_env": "K_ENGINE"}},
        "models": [{"id": "a", "backend": "s"}]}))
    with pytest.raises(config.ConfigError, match="K_APP"):
        config.load(file)
    keys.write_text("# comment\n\nK_APP = first-key-of-the-app\nK_ADMIN='two=2-key-of-the-admin'\nK_ENGINE=three\n")
    keys.chmod(0o644)
    monkeypatch.setenv("K_ENGINE", "from-environment")
    cfg = config.load(file)
    assert (cfg.api_keys, cfg.admin_key, cfg.backends["s"].api_key) == (
        {"app": "first-key-of-the-app"}, "two=2-key-of-the-admin", "from-environment")
    assert "chmod 600" in caplog.text and not any(k in repr(cfg) for k in ("first", "two=2", "from-environment"))
    keys.write_text("K_APP=one\nsecret without a name\n")
    with pytest.raises(config.ConfigError, match="line 2") as e:
        config.load(file)
    assert "secret" not in str(e.value)


def test_a_key_in_the_yaml_is_refused_without_repeating_it():
    with pytest.raises(config.ConfigError, match="keys do not belong") as e:
        config.parse({"backends": {"s": {"type": "strata", "url": "http://x", "api_key": "hush"}}, "models": []})
    assert "hush" not in str(e.value)


def test_a_key_in_place_of_its_name_is_refused_without_repeating_it():
    for server in ({"api_keys": {"any": "sk-hush"}}, {"api_keys": {"any": "0ab3hush"}}, {"admin_key_env": "abhush"}):
        with pytest.raises(config.ConfigError, match="keys.env") as e:
            config.parse({"server": server, "backends": {"s": {"type": "strata", "url": "http://x"}},
                          "models": [{"id": "a", "backend": "s"}]})
        assert "hush" not in str(e.value)


@pytest.mark.parametrize("keys, name", [({"any": "K_A"}, "tool · 127.0.0.1"), ({"app": "K_A", "web": "K_B"}, "app")])
def test_a_shared_key_does_not_hide_who_is_asking(monkeypatch, keys, name):
    monkeypatch.setenv("K_A", "a" * 16)
    monkeypatch.setenv("K_B", "b" * 16)

    async def go():
        async with gateway(server={"api_keys": keys}) as g:
            head = {"Authorization": "Bearer " + "a" * 16, "User-Agent": "tool/1.0"}
            async with g.http.post(g.url + "/v1/chat/completions", json={"model": "flash"}, headers=head) as r:
                assert r.status == 200
            await g.until(lambda: g.rt.store.requests(1))
            assert g.rt.store.requests(1)[0]["client"] == name
    asyncio.run(go())


CONTEXT = {"flash": {"context": 200000, "modalities": ["text", "image"]}, "coder": {"context": 8192, "max_output": 1000}}


@scenario(models=CONTEXT)
async def test_settings_for_clients(g):
    async def get(path, **query):
        async with g.http.get(g.url + "/api/connect" + path, params=query) as r:
            return r.status, await r.json()

    _, choice = await get("")
    assert [m["id"] for m in choice["models"]] == ["flash", "coder", "tiny"] and choice["default"] == "flash"
    texts = {}
    for tool in choice["tools"]:
        status, got = await get("/" + tool["id"], url="http://box:9000", models="flash,coder", default="coder")
        assert status == 200 and "http://box:9000" in got["text"] and "tiny" not in got["text"]
        assert "coder" in got["text"] and ("flash" in got["text"]) == tool["several"]
        texts[tool["id"]] = got["text"]
    oc = json.loads(texts["opencode"])
    assert oc["model"] == "inferry/coder" and list(oc["providers"]["inferry"]["models"]) == ["coder", "flash"]
    assert oc["providers"]["inferry"]["models"]["coder"]["limit"] == {"context": 8192, "output": 1000}
    assert oc["providers"]["inferry"]["models"]["flash"]["limit"] == {"context": 200000, "output": 32000}
    env = json.loads(texts["claude-code"])["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://box:9000" and env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "coder"
    cx = tomllib.loads(texts["codex"])
    assert cx["model"] == "coder" and "env_key" not in cx["model_providers"]["inferry"]     # no key is asked for here
    assert g.url in (await get("/opencode"))[1]["text"]
    assert (await get("/nothing"))[0] == (await get("/pi", models="whisper"))[0] == 404


def test_settings_for_clients_never_hold_a_key(monkeypatch):
    monkeypatch.setenv("K_CLIENT", "client-test-key-0123")

    async def go():
        async with gateway(server={"api_keys": {"any": "K_CLIENT"}}) as g:
            async with g.http.get(g.url + "/api/connect/codex") as r:
                assert r.status == 401
            for tool in clients.TOOLS:
                async with g.http.get(f"{g.url}/api/connect/{tool}", headers={"X-Api-Key": "client-test-key-0123"}) as r:
                    text = await r.text()
                    assert r.status == 200 and "client-test-key-0123" not in text
                    assert clients.KEY in text or clients.KEY_VAR in text
    asyncio.run(go())


def test_a_started_engine_gets_its_own_key_and_no_other(monkeypatch):
    for name in ("K_CLIENT", "K_ENGINE", "OTHER"):
        monkeypatch.setenv(name, name.lower() + "-0123456789")
    raw = {"server": {"api_keys": {"c": "K_CLIENT"}},
           "backends": {"l": {"type": "llamacpp", "url": "http://x", "api_key_env": "K_ENGINE",
                              "service": {"type": "process", "command": ["x"]}}},
           "models": [{"id": "a", "backend": "l"}]}

    def env():
        cfg = config.parse(raw)
        return create(cfg.backends["l"], None, cfg.key_names).service._environment()
    got = env()
    assert got["LLAMA_API_KEY"] == "k_engine-0123456789" and got["OTHER"] == "other-0123456789"
    assert not {"K_CLIENT", "K_ENGINE"} & got.keys()
    raw["backends"]["l"]["service"]["key_env"] = "MY_KEY"
    assert env()["MY_KEY"] == "k_engine-0123456789" and "LLAMA_API_KEY" not in env()


def test_a_server_without_unload_is_started_and_stopped(tmp_path, unused_port=18733):
    script = tmp_path / "server.py"
    script.write_text(textwrap.dedent("""
        import sys, time
        from http.server import BaseHTTPRequestHandler, HTTPServer
        class H(BaseHTTPRequestHandler):
            def reply(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
            do_GET = do_POST = reply
            def log_message(self, *a): pass
        time.sleep(0.3)
        HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
    """))

    async def go():
        cfg = config.parse({
            "scheduler": {**FAST, "idle_unload_s": 0.3},
            "backends": {"x": {"type": "openai", "url": f"http://127.0.0.1:{unused_port}", "service": {
                "type": "process", "command": [sys.executable, str(script), str(unused_port)]}}},
            "models": [{"id": "omni", "backend": "x"}]})
        rt = Runtime(cfg, Store(":memory:"), NoGpu())
        await rt.start()
        try:
            job = rt.submit("omni", {})
            await asyncio.wait_for(job.meta["turn"], 10)
            proc = rt.engines["x"].service.proc
            assert proc.returncode is None
            rt.finish(job, "ok")
            await asyncio.wait_for(proc.wait(), 10)
            async with asyncio.timeout(10):
                while rt.sched.phase is not Phase.EMPTY:
                    await asyncio.sleep(0.05)
        finally:
            await rt.stop()
    asyncio.run(go())


@pytest.mark.parametrize("change, message", [
    ({"scheduler": {"grase_s": 1}}, "unknown keys: grase_s"),
    ({"scheduler": {"grace_s": -1}}, "non-negative"),
    ({"models": [{"id": "a", "backend": "zzz"}]}, "unknown backend"),
    ({"models": [{"id": "a", "backend": "s"}, {"id": "b", "backend": "s"}]}, "holds one model"),
    ({"models": [{"id": "a", "backend": "s", "aliases": ["a"]}]}, "used twice"),
    ({"backends": {"s": {"type": "openai", "url": "http://x"}}}, "no unload command"),
    ({"backends": {"s": {"type": "whispercpp", "url": "http://x"}}}, "no unload command"),
    ({"default_model": "q"}, "unknown model"),
    ({"default_model": ["a"]}, "unknown model"),
    ({"backends": ["s"]}, "backends: expected a mapping"),
    ({"backends": {"s": "strata"}}, "backends.s: expected a mapping"),
    ({"models": {"a": {"backend": "s"}}}, "models: expected a list"),
    ({"models": ["a"]}, "every model: expected a mapping"),
    ({"models": [{"id": "a", "backend": ["s"]}]}, "name of a backend"),
    ({"models": [{"id": "a", "backend": "s", "aliases": [1]}]}, "list of strings"),
    ({"scheduler": [1]}, "scheduler: expected a mapping"),
    ({"server": {"port": 99999}}, "up to 65535"),
    ({"gpu_index": "a"}, "gpu_index"),
    ({"server": {"key_guard": {"max": 3}}}, "server.key_guard: unknown keys: max"),
])
def test_config_mistakes_are_named(change, message):
    good = {"backends": {"s": {"type": "strata", "url": "http://x"}}, "models": [{"id": "a", "backend": "s"}]}
    config.parse(good)
    with pytest.raises(config.ConfigError, match=message):
        config.parse({**good, **change})


def test_paths_of_an_engine_count_from_the_config(tmp_path):
    (tmp_path / "config.yaml").write_text(json.dumps({
        "backends": {"x": {"type": "openai", "url": "http://x", "service": {
            "type": "process", "command": [sys.executable, "-c", "print(1)"], "log": "logs/x.log"}}},
        "models": [{"id": "a", "backend": "x"}]}))
    service = config.load(tmp_path / "config.yaml").backends["x"].service
    assert (service.cwd, service.log) == (str(tmp_path), str(tmp_path / "logs/x.log"))

    async def go():
        s = Service(service)
        await s.start()
        await s.proc.wait()
    asyncio.run(go())
    assert (tmp_path / "logs/x.log").read_text() == "1\n"
