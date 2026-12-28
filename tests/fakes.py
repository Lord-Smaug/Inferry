"""Stand-ins for the engines, faithful to the endpoints Inferry uses. They record what they were told."""

import asyncio
import json

from aiohttp import web


class Card:
    """The GPU: records which models hold it, so that a test can prove there was never more than one."""

    def __init__(self):
        self.held, self.most, self.log = set(), 0, []

    def take(self, m):
        self.held.add(m)
        self.most = max(self.most, len(self.held))
        self.log.append(("load", m))

    def drop(self, m):
        self.held.discard(m)
        self.log.append(("unload", m))


class Engine:
    def __init__(self, card):
        self.card, self.busy, self.seen, self.cut = card, 0, [], 0
        self.token_s, self.tokens, self.fail_load, self.load_s = 0.01, 3, 0, 0.05
        self.runner = self.url = self.key = None

    async def up(self, port=0):
        app = web.Application(middlewares=[self.guard])
        self.routes(app.router)
        app.router.add_post("/v1/{p:.+}", self.answer)
        self.runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    async def down(self):
        await self.runner.cleanup()

    @web.middleware
    async def guard(self, request, handler):           # as in Strata and llama-server: only /health is open
        if self.key and request.path != "/health" and request.headers.get("Authorization") != f"Bearer {self.key}":
            return web.json_response({"error": {"message": "Invalid API Key", "code": 401}}, status=401)
        return await handler(request)

    async def before(self, body): ...

    async def answer(self, request):
        body = await request.json()
        self.seen.append(body)
        if body.get("bad"):
            return web.json_response({"error": {"message": "context too long"}}, status=400)
        await self.before(body)
        self.busy += 1
        try:
            await asyncio.sleep(body.get("wait", 0))
            n = body.get("n_tokens", self.tokens)
            usage = {"prompt_tokens": 7, "completion_tokens": n, "prompt_tokens_details": {"cached_tokens": 2}}
            if not body.get("stream"):
                await asyncio.sleep(n * self.token_s)
                return web.json_response({"choices": [{"message": {"content": "x" * n}}], "usage": usage})
            r = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await r.prepare(request)
            for i in range(n):
                await asyncio.sleep(self.token_s)
                if body.get("die_at") == i:
                    request.transport.close()
                    return r
                await r.write(b"data: " + json.dumps({"choices": [{"delta": {"content": "x"}}]}).encode() + b"\n\n")
            await r.write(b"data: " + json.dumps({"choices": [], "usage": usage}).encode() + b"\n\ndata: [DONE]\n\n")
            return r
        except (asyncio.CancelledError, ConnectionError):
            self.cut += 1
            raise
        finally:
            self.busy -= 1


class FakeStrata(Engine):
    def __init__(self, card, name="flash"):
        super().__init__(card)
        self.name, self.loaded, self.refuse, self.silent = name, False, False, False

    def routes(self, r):
        r.add_get("/health", self.health)
        r.add_get("/slots", self.slots)
        r.add_get("/metrics", self.metrics)
        r.add_post("/load", self.load)
        r.add_post("/unload", self.unload)

    async def health(self, request):
        return await self._j({"status": "ok", "loaded": self.loaded}, 500 if self.silent else 200)

    async def slots(self, request):
        return await self._j([{"id": 0, "is_processing": self.busy > 0}] if self.loaded else [])

    async def metrics(self, request):
        return await self._j({"live": {"state": "generating" if self.busy else "idle"}})

    async def _j(self, x, status=200):
        return web.json_response(x, status=status)

    async def load(self, request):
        assert request.content_type == "application/json"
        if self.fail_load:
            self.fail_load -= 1
            return await self._j({"error": {"message": "no VRAM"}}, 503)
        await self.before(None)
        return await self._j({"status": "loaded"})

    async def before(self, body):                    # like the real one: any request loads the model
        if not self.loaded:
            await asyncio.sleep(self.load_s)
            self.loaded = True
            self.card.take(self.name)

    async def unload(self, request):
        assert request.content_type == "application/json"
        if self.refuse:
            return await self._j({"error": {"message": "still releasing GPU/RAM"}}, 503)
        if self.busy:
            return await self._j({"status": "busy"}, 409)
        if not self.loaded:
            return await self._j({"status": "not loaded"})
        self.loaded = False
        self.card.drop(self.name)
        return await self._j({"status": "unloaded"})


class FakeWhisper(FakeStrata):
    """A faster-whisper server: /load and /unload as in Strata, a recording instead of JSON."""

    async def health(self, request):
        return await self._j({"status": "ok", "loaded": self.loaded, "busy": self.busy > 0,
                              "audio_total": 60 if self.busy else None, "audio_done": 15 if self.busy else None})

    async def answer(self, request):
        form = await request.post()
        seen = {k: (v.filename, v.content_type, v.file.read()) if hasattr(v, "file") else v for k, v in form.items()}
        self.seen.append({"path": request.match_info["p"], **seen})
        await self.before(None)
        self.busy += 1
        try:
            await asyncio.sleep(self.tokens * self.token_s)
            if seen.get("stream") == "true":
                text = [{"type": "transcript.text.delta", "delta": "hi"}, {"type": "transcript.text.done", "text": "hi"}]
                return web.Response(text="".join(f"data: {json.dumps(e)}\n\n" for e in text),
                                    content_type="text/event-stream")
            return web.json_response({"text": "hi", "usage": {"type": "duration", "seconds": 1}})
        except asyncio.CancelledError:
            self.cut += 1
            raise
        finally:
            self.busy -= 1


class FakeLlama(Engine):
    def __init__(self, card, *names):
        super().__init__(card)
        self.state = {n: {"value": "unloaded"} for n in names}

    def routes(self, r):
        r.add_get("/models", self.models)
        r.add_get("/slots", self.slots)
        r.add_post("/models/load", self.load)
        r.add_post("/models/unload", self.unload)

    async def models(self, request):
        return web.json_response({"data": [{"id": n, "status": s} for n, s in self.state.items()]})

    async def slots(self, request):
        return web.json_response([{"id": 0, "is_processing": self.busy > 0}])

    async def load(self, request):
        n = (await request.json())["model"]
        if self.state[n]["value"] != "unloaded":
            return web.json_response({"error": {"message": "model is already running"}}, status=400)
        self.state[n] = {"value": "loading"}
        asyncio.get_running_loop().call_later(self.load_s, self._loaded, n)
        return web.json_response({"success": True})

    def _loaded(self, n):
        if self.fail_load:
            self.fail_load -= 1
            self.state[n] = {"value": "unloaded", "failed": True, "exit_code": 1}
        else:
            self.state[n] = {"value": "loaded"}
            self.card.take(n)

    async def unload(self, request):
        n = (await request.json())["model"]
        if self.state[n]["value"] == "unloaded":
            return web.json_response({"error": {"message": "model is not running"}}, status=400)
        assert not self.busy, "the real one would kill the running request"
        self.state[n] = {"value": "unloaded"}
        self.card.drop(n)
        return web.json_response({"success": True})

    async def before(self, body):
        assert self.state[body["model"]]["value"] == "loaded", "a request reached a model that is not loaded"
