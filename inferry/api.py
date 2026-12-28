"""HTTP: the inference proxy, the control API and the dashboard."""

from __future__ import annotations

import asyncio
import json
import time
from importlib.resources import files
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import __version__, clients
from .access import Guesses, bearer, client_name, foreign_page, known_host, product, same
from .config import Config, ModelConfig
from .engines import EngineDenied
from .forms import Form, FormError
from .runtime import JobFailed, Runtime
from .scheduler import Job, Phase
from .usage import UsageReader

INFERENCE_PATHS = ("chat/completions", "completions", "embeddings", "responses", "messages", "messages/count_tokens",
                   "rerank")
AUDIO_PATHS = ("audio/transcriptions", "audio/translations")
ANSWER_HEADERS = ("Content-Type", "Retry-After", "X-Request-Id", "Content-Encoding")
PASS_HEADERS = ("Accept", "Anthropic-Version", "Anthropic-Beta", "User-Agent")
HISTORY_WINDOW_S = 3600

RT = web.AppKey("runtime", Runtime)
GUESSES = web.AppKey("guesses", Guesses)
RECORDED = web.RequestKey("recorded", bool)          # the request is in the queue, so it will be in the history


def error_body(path: str, message: str, code: str, status: int) -> dict:
    kind = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
            404: "not_found_error", 413: "invalid_request_error", 429: "rate_limit_error"}.get(status, "server_error")
    if path.startswith("messages"):
        return {"type": "error", "error": {"type": "api_error" if kind == "server_error" else kind, "message": message}}
    return {"error": {"message": message, "type": kind, "code": code, "param": None}}


def json_error(path: str, status: int, code: str, message: str, headers: dict[str, str] | None = None) -> web.Response:
    # OpenAI SDKs repeat failed calls on their own; a request the operator cancelled must stay cancelled.
    headers = headers or {"cancelled_by_operator": {"x-should-retry": "false"}, "shutting_down": {"Retry-After": "3"}}.get(code)
    return web.json_response(error_body(path, message, code, status), status=status, headers=headers)


def sse_error(path: str, status: int, code: str, message: str) -> bytes:
    data = json.dumps(error_body(path, message, code, status), ensure_ascii=False)
    if path.startswith("messages"):
        return f"event: error\ndata: {data}\n\n".encode()
    if path.startswith("responses"):
        return f"event: error\ndata: {json.dumps({'type': 'error', 'code': code, 'message': message})}\n\n".encode()
    return f"data: {data}\n\ndata: [DONE]\n\n".encode()


# ---- access

def check_admin(request: web.Request, cfg: Config) -> web.Response | None:
    if cfg.server.admin_key_env or cfg.server.api_keys:
        key = bearer(request)
        if not any([same(key, want) for want in cfg.dashboard_keys]):
            return json_error("", 401, "admin_key_required", "the dashboard needs a key")
    if request.method != "GET":
        # A web page elsewhere must not be able to steer the GPU through the visitor's browser.
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.host:
            return json_error("", 403, "foreign_origin", "control requests are accepted from Inferry's own page only")
        if request.content_type != "application/json":
            return json_error("", 415, "json_required", "send application/json")
    return None


# ---- inference

class ClientGone(Exception):
    """The client closed its connection."""


class Exchange:
    """One client request on its way through the queue and the engine."""

    OPEN_S = 1.0             # a stream that has to queue is answered with its headers after this time

    def __init__(self, request: web.Request, rt: Runtime, path: str, model: ModelConfig, body: dict | Form, client: str):
        self.request, self.rt, self.path, self.model, self.body = request, rt, path, model, body
        json_answer = True
        if isinstance(body, Form):
            self.stream = body.get("stream", "").lower() in ("true", "1") and rt.engine(model.id).streams_audio
            json_answer = body.get("response_format", "json") in ("json", "verbose_json")
        else:
            self.stream = body.get("stream") is True
        self.resp: web.StreamResponse | None = None
        self.relaying = False                          # bytes of the engine's answer are already out
        blanks = rt.cfg.server.json_keepalive and json_answer
        self.keepalive = rt.cfg.server.stream_keepalive_s if self.stream or blanks else 0
        self.meta = {"client": client, "path": path, "stream": self.stream, "bytes": request.content_length}

    async def _open(self) -> None:
        """Send the headers now, so that the client's timeout for them stops running."""
        kind = "text/event-stream" if self.stream else "application/json"
        self.resp = web.StreamResponse(headers={"Content-Type": kind, "Cache-Control": "no-cache",
                                                "X-Accel-Buffering": "no"})
        await self._prepare()

    async def _prepare(self) -> None:
        try:
            await self.resp.prepare(self.request)
        except ConnectionError as e:
            raise ClientGone from e

    async def _send(self, data: bytes) -> None:
        try:
            await self.resp.write(data)
        except ConnectionError as e:
            raise ClientGone from e

    async def _patiently(self, awaitable, first: float | None = None):
        """Await something slow; keep the connection alive meanwhile with bytes every client ignores:
        SSE comments, or blanks before a JSON document. `first`: a shorter wait before the headers go out."""
        task = asyncio.ensure_future(awaitable)
        try:
            while True:
                pause = self.keepalive if self.resp or first is None else min(first, self.keepalive)
                done, _ = await asyncio.wait({task}, timeout=pause or None)
                if done:
                    return task.result()
                if self.resp is None:
                    await self._open()
                await self._send(b": waiting\n\n" if self.stream else b" ")
        finally:
            if not task.done():
                task.cancel()

    async def fail(self, status: int, code: str, message: str) -> web.StreamResponse:
        if self.resp is None:
            return json_error(self.path, status, code, message)
        if self.stream:
            await self._send((b"\n\n" if self.relaying else b"") + sse_error(self.path, status, code, message))
        elif not self.relaying:
            await self._send(json.dumps(error_body(self.path, message, code, status)).encode())
        elif self.request.transport:                   # half a JSON document: only a broken connection says so
            self.request.transport.close()
            return self.resp
        return await self._end()

    async def _end(self) -> web.StreamResponse:
        try:
            await self.resp.write_eof()
        except ConnectionError:
            pass                                       # everything was sent; the client did not wait for the end
        return self.resp

    async def run(self) -> web.StreamResponse:
        rt = self.rt
        try:
            job = rt.submit(self.model.id, self.meta)
        except JobFailed as e:
            return await self.fail(e.status, e.code, e.message)
        self.request[RECORDED] = True
        try:
            return await self._run(job)
        except (asyncio.CancelledError, ClientGone) as e:
            # A waiting request just disappears; a started one holds its slot until the engine is idle.
            rt.finish(job, "client_gone", clean=job.started is None)
            if isinstance(e, ClientGone):
                return self.resp
            raise
        except Exception as e:
            rt.finish(job, "error", f"{type(e).__name__}: {e}"[:300], clean=False)
            raise

    async def _run(self, job: Job) -> web.StreamResponse:
        rt, retries = self.rt, 0
        while True:
            try:
                limit = rt.cfg.server.queue_timeout_s
                left = None if limit is None else max(0.0, limit - (time.monotonic() - job.arrival))
                await self._patiently(asyncio.wait_for(asyncio.shield(job.meta["turn"]), left),
                                      self.OPEN_S if self.stream else None)
            except JobFailed as e:
                rt.finish(job, "cancelled" if e.code == "cancelled_by_operator" else "error", e.message)
                return await self.fail(e.status, e.code, e.message)
            except TimeoutError:
                if job.started is not None:            # its turn came in the very same moment
                    continue
                rt.finish(job, "expired", "queue timeout")
                return await self.fail(504, "queue_timeout", "the request waited in the queue longer than allowed")
            try:
                return await self._forward(job)
            except aiohttp.ClientConnectorError as e:
                # Nobody listened, so the request was certainly not run: give it another turn.
                retries += 1
                if retries > 2 or not self.model.gpu:
                    rt.finish(job, "error", str(e))
                    return await self.fail(503, "engine_unreachable", f"the engine of {self.model.id} is not reachable")
                rt.retry(job)

    async def _forward(self, job: Job) -> web.StreamResponse:
        rt = self.rt
        self.model = rt.cfg.models[job.model]          # the config may have been reloaded while the request waited
        engine = rt.engine(job.model)
        headers = {k: v for k in PASS_HEADERS if (v := self.request.headers.get(k))}
        headers |= {"Accept-Encoding": "identity", **engine.headers()}
        if isinstance(self.body, Form):
            path, form = engine.audio_request(self.path, self.body)
            content = {"data": form.with_value("model", self.model.upstream).encode()}
        else:
            path, content = self.path, {"json": {**self.body, "model": self.model.upstream}}
        sent = time.monotonic()
        reader = UsageReader(self.stream)
        upstream = post = None
        try:
            post = asyncio.ensure_future(rt.http.post(
                f"{engine.cfg.url}/v1/{path}", **content, headers=headers, params=self.request.query,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)))
            job.meta["abort"] = post.cancel            # without a stream the headers come only with the whole answer
            try:
                upstream = await self._patiently(post)
            except asyncio.CancelledError:
                if (job.meta.get("cancelled") or job.meta.get("given_up")) and post.cancelled():
                    raise aiohttp.ClientConnectionError("given up by Inferry") from None
                raise
            job.meta["abort"] = upstream.close
            if job.meta.get("cancelled"):
                upstream.close()
            if upstream.status == 401:                 # about our key; the client would look for the fault in its own
                why = str(EngineDenied(engine.cfg))
                rt.finish(job, "error", why)
                return await self.fail(502, "engine_denied", f"{self.model.id}: {why}")
            ok = upstream.status < 400
            if not ok and self.resp is not None:       # the 200 is already out: tell the error inside the answer
                text = (await upstream.read()).decode(errors="replace")
                try:
                    e = json.loads(text)["error"]
                    text = e.get("message", text) if isinstance(e, dict) else str(e)
                except (ValueError, KeyError, TypeError):
                    pass
                rt.finish(job, "error", text[:300])
                return await self.fail(upstream.status, "engine_error", text[:2000])
            if ok and self.stream and self.resp is None and self.keepalive:
                await self._open()                     # the prompt may take a minute to read before the first byte
            if self.resp is None:
                self.resp = web.StreamResponse(status=upstream.status, headers={
                    k: v for k in ANSWER_HEADERS if (v := upstream.headers.get(k))} | {"X-Accel-Buffering": "no"})
                await self._prepare()
            chunks = upstream.content.iter_any()
            first = True
            while True:
                try:
                    # Comments may only go between events: once the engine has begun to answer, it sets the pace.
                    chunk = await (self._patiently(anext(chunks)) if first else anext(chunks))
                except StopAsyncIteration:
                    break
                first = False
                job.meta["heard"] = time.monotonic()
                reader.feed(chunk)
                job.meta["output"] = reader.deltas
                if reader.first_token:
                    job.meta["first_token"] = reader.first_token
                self.relaying = True
                await self._send(chunk)
            reader.close()
            error = None if ok else f"the engine answered {upstream.status}"
            if job.meta.get("cancelled"):
                rt.finish(job, "cancelled", clean=False, **reader.numbers(sent))
                return await self.fail(400, "cancelled_by_operator", "the request was cancelled in the Inferry dashboard")
            rt.finish(job, "ok" if ok and not reader.failed else "error", reader.failed or error, **reader.numbers(sent))
            return await self._end()
        except aiohttp.ClientConnectorError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as e:
            if job.meta.get("cancelled"):
                rt.finish(job, "cancelled", clean=False, **reader.numbers(sent))
                return await self.fail(400, "cancelled_by_operator", "the request was cancelled in the Inferry dashboard")
            rt.finish(job, "error", f"the engine broke off the answer: {type(e).__name__}", clean=False,
                      **reader.numbers(sent))
            return await self.fail(502, "engine_disconnected", "the engine broke off the answer")
        finally:
            # The client may leave in the very moment the engine begins to answer: then only `post` has the response.
            if upstream is None and post and post.done() and not post.cancelled() and not post.exception():
                upstream = post.result()
            if upstream is not None:
                upstream.close()                       # or the engine would go on writing for nobody


async def infer(request: web.Request) -> web.StreamResponse:
    rt, path = request.app[RT], request.match_info["path"].strip("/")
    audio = path in AUDIO_PATHS
    if not audio and path not in INFERENCE_PATHS and path not in rt.cfg.server.extra_paths:
        return json_error(path, 404, "unknown_path", f"/v1/{path} is not served here")
    client = client_name(request, rt.cfg)
    if client is None:
        return json_error(path, 401, "invalid_api_key", "a valid API key is required")
    if audio:
        if request.content_type != "multipart/form-data":
            return json_error(path, 415, "form_required", "send multipart/form-data")
        try:
            body = await Form.read(request, rt.cfg.server.max_body_mib << 20)
        except FormError as e:
            return json_error(path, e.status, "invalid_form", str(e))
        if not body.has_file("file"):
            return json_error(path, 400, "file_required", "the form has no 'file' with a recording")
    else:
        if request.content_type != "application/json":
            return json_error(path, 415, "json_required", "send application/json")
        try:
            body = json.loads(await request.read())
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
        except (ValueError, RecursionError) as e:
            return json_error(path, 400, "invalid_json", f"the body is not valid JSON: {e}")
    name = body.get("model")
    name = name if isinstance(name, str) and name else None
    model = rt.cfg.default_speech_model() if audio and name is None else rt.cfg.resolve(name)
    if model is None:
        what = "the request names no model and there is no default" if name is None else f"the model {name!r} is not configured"
        return json_error(path, 404, "model_not_found", f"{what}; available: {', '.join(rt.cfg.models)}")
    # Told now: otherwise the GPU would change its model only to hear "no such path" from the engine.
    if audio and "audio" not in model.modalities:
        return json_error(path, 400, "wrong_model", f"{model.id} does not take recordings (no 'audio' in its modalities)")
    if not audio and rt.cfg.is_speech(model):
        return json_error(path, 400, "wrong_model", f"{model.id} only recognizes speech: use /v1/audio/transcriptions")
    return await Exchange(request, rt, path, model, body, client).run()


def model_entry(rt: Runtime, m: ModelConfig) -> dict:
    e = {"id": m.id, "object": "model", "created": int(rt.started_at), "owned_by": "inferry", "name": m.name,
         "status": {"value": model_state(rt, m)}, "architecture": {"input_modalities": list(m.modalities),
                                                                    "output_modalities": ["text"]}}
    if m.context:
        e |= {"context_length": m.context, "max_model_len": m.context}
    return e


def model_state(rt: Runtime, m: ModelConfig) -> str:
    s = rt.sched
    if not m.gpu:
        st = rt.status.get(m.id)
        return "loaded" if st and st.up else "unavailable"
    if s.owner == m.id:
        return {Phase.LOADING: "loading", Phase.READY: "loaded", Phase.UNLOADING: "unloading"}[s.phase]
    return "unloaded"


async def models(request: web.Request) -> web.Response:
    rt = request.app[RT]
    if client_name(request, rt.cfg) is None:
        return json_error("", 401, "invalid_api_key", "a valid API key is required")
    wanted = request.match_info.get("id")
    if wanted:
        m = rt.cfg.resolve(wanted)
        return web.json_response(model_entry(rt, m)) if m else json_error("", 404, "model_not_found", "no such model")
    data = []
    for m in rt.cfg.models.values():
        e = model_entry(rt, m)
        data += [e, *({**e, "id": a, "alias_of": m.id} for a in m.aliases)]
    return web.json_response({"object": "list", "data": data})


# ---- dashboard

def snapshot(rt: Runtime) -> dict:
    """Everything the dashboard shows. Times are Unix seconds."""
    now, wall, s = time.monotonic(), time.time(), rt.sched

    def at(t: float | None) -> float | None:
        return None if t is None else wall + (t - now)

    def job(j: Job, **extra) -> dict:
        return {"id": j.id, "model": j.model, "client": j.meta.get("client"), "path": j.meta.get("path"),
                "stream": j.meta.get("stream"), "bytes": j.meta.get("bytes"), "arrived": at(j.arrival),
                "started": at(j.started), "output": j.meta.get("output"), "first_token": at(j.meta.get("first_token")),
                "cancelled": bool(j.meta.get("cancelled")), **extra}

    d = s.decide(now)
    run, load = rt.estimates
    turns = [{"model": t.model, "needs_load": t.needs_load, "load_s": load.get(t.model),
              "starts": None if t.starts_in is None or s.paused else wall + t.starts_in,
              "jobs": [job(j) for j in t.jobs]} for t in s.forecast(now, run.get, load.get)]
    turns += [{"model": m, "needs_load": False, "load_s": None, "starts": None, "jobs": [job(j) for j in s.queues[m]]}
              for m in s.cpu_models if s.queues[m]]
    totals = rt.store.totals(wall - 86400)
    return {
        "now": wall, "started": rt.started_at, "paused": s.paused,
        "gpu": {"phase": s.phase, "owner": s.owner, "since": at(s.ready_since if s.phase is Phase.READY else s.load_began)
                if s.owner else None, "load_estimate_s": load.get(s.owner), "problem": rt.problem,
                "hold": d.hold, "hold_until": at(d.hold_until), "draining": d.draining,
                "idle_unload_at": at(s.idle_unload_at()), "live": rt.live.__dict__, "intruders": sorted(rt.intruders)},
        "running": [job(j) for a in s.active.values() for j in sorted(a, key=lambda j: j.seq)],
        "turns": turns,
        "models": [{"id": m.id, "name": m.name, "aliases": m.aliases, "engine": rt.cfg.backends[m.backend].type,
                    "backend": m.backend, "gpu": m.gpu, "state": model_state(rt, m),
                    "up": rt.status[m.id].up if m.id in rt.status else None, "queued": len(s.queues[m.id]),
                    "priority": m.policy.priority, "idle_unload_s": m.policy.idle_unload_s, "context": m.context,
                    "cooldown_until": at(t) if (t := s.cooldown.get(m.id, 0)) > now else None,
                    "load_s": load.get(m.id), "day": totals.get(m.id)} for m in rt.cfg.models.values()],
        "hardware": {"static": rt.hw.static, "error": rt.hw.error, "history": list(rt.hw.history),
                     "processes": rt.hw.processes()},
        "spans": rt.store.spans(wall - HISTORY_WINDOW_S), "window_s": HISTORY_WINDOW_S,
        "recent": rt.store.requests(40), "events": rt.store.events(40),
    }


async def state(request: web.Request) -> web.Response:
    rt = request.app[RT]
    return check_admin(request, rt.cfg) or web.json_response(snapshot(rt), headers={"Cache-Control": "no-store"})


async def connect(request: web.Request) -> web.Response:
    """Settings for a coding tool, ready to paste; without a tool, what there is to choose from."""
    cfg, tool = request.app[RT].cfg, request.match_info.get("tool")
    if denied := check_admin(request, cfg):
        return denied
    if tool is None:
        return web.json_response({
            "tools": [{"id": i, "name": t.name, "several": t.several} for i, t in clients.TOOLS.items()],
            "models": [{"id": m.id, "name": m.name} for m in clients.chat_models(cfg)],
            "default": m.id if (m := cfg.resolve(None)) else None})
    q = request.query
    try:
        return web.json_response(clients.export(cfg, tool, q.get("url") or f"{request.scheme}://{request.host}",
                                                [i for i in q.get("models", "").split(",") if i], q.get("default")))
    except KeyError as e:
        return json_error("", 404, "not_found", f"no such tool or text model: {e.args[0]}")


async def control(request: web.Request) -> web.Response:
    rt = request.app[RT]
    if denied := check_admin(request, rt.cfg):
        return denied
    what, target = request.match_info["what"], request.match_info.get("target")
    if what == "pause":
        rt.pause()
    elif what == "resume":
        rt.resume()
    elif what == "cancel":
        if not rt.cancel(target):
            return json_error("", 404, "no_such_request", "this request is no longer here")
    elif target not in rt.cfg.models or not rt.cfg.models[target].gpu:
        return json_error("", 404, "model_not_found", "no such GPU model")
    elif what == "load":
        if rt.sched.paused:
            return json_error("", 409, "paused", "resume first")
        rt.request_load(target)
    elif not rt.request_unload(target):
        return json_error("", 409, "not_loaded", "this model is not loaded")
    return web.json_response({"ok": True})


async def prometheus(request: web.Request) -> web.Response:
    rt = request.app[RT]
    if denied := check_admin(request, rt.cfg):
        return denied
    s, now, out = rt.sched, time.monotonic(), []

    def metric(name: str, kind: str, rows: list[tuple[dict, float]]) -> None:
        out.append(f"# TYPE inferry_{name} {kind}")
        for labels, v in rows:
            text = ",".join(f'{k}="{str(x).replace(chr(92), "").replace(chr(34), "")}"' for k, x in labels.items())
            out.append(f"inferry_{name}{{{text}}} {v}" if text else f"inferry_{name} {v}")

    metric("queue_depth", "gauge", [({"model": m}, len(q)) for m, q in s.queues.items()])
    metric("queue_oldest_seconds", "gauge", [({"model": m}, round(now - q[0].arrival, 3) if q else 0)
                                              for m, q in s.queues.items()])
    metric("running", "gauge", [({"model": m}, len(a)) for m, a in s.active.items()])
    metric("model_loaded", "gauge", [({"model": m}, int(s.owner == m and s.phase is Phase.READY)) for m in s.queues])
    metric("requests_total", "counter", [({"model": m, "outcome": o}, n) for (m, o), n in sorted(rt.counters.items())])
    metric("paused", "gauge", [({}, int(s.paused))])
    if rt.hw.history and "vram_used" in (h := rt.hw.history[-1]):
        metric("vram_used_bytes", "gauge", [({}, h["vram_used"])])
        metric("vram_total_bytes", "gauge", [({}, h["vram_total"])])
    return web.Response(text="\n".join(out) + "\n")


async def health(request: web.Request) -> web.Response:
    rt = request.app[RT]
    return web.json_response({"status": "ok", "service": "inferry", "version": __version__, "phase": rt.sched.phase,
                              "model": rt.sched.owner, "paused": rt.sched.paused})


STATIC = {"": ("index.html", "text/html"), "app.js": ("app.js", "text/javascript"),
          "style.css": ("style.css", "text/css"), "favicon.svg": ("favicon.svg", "image/svg+xml")}


async def page(request: web.Request) -> web.Response:
    found = STATIC.get(request.match_info.get("file", ""))
    if not found:
        raise web.HTTPNotFound
    return web.Response(body=files("inferry").joinpath("web", found[0]).read_bytes(), content_type=found[1],
                        charset="utf-8", headers={
                            "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
                            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                       "frame-ancestors 'none'"})


@web.middleware
async def note_refusals(request: web.Request, handler) -> web.StreamResponse:
    """Requests turned away before the queue are in no other record; without this a client's mistake is invisible."""
    def note(status: int, why: str) -> None:
        if status >= 400 and not request.get(RECORDED) and not request.path.startswith("/api/"):
            request.app[RT].refused(f"{product(request)} · {request.remote}: {request.method} {request.path[:100]} "
                                    f"answered {status}: {why[:200]}")
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        note(e.status, e.reason)
        raise
    if resp.status >= 400 and isinstance(resp, web.Response):
        try:
            why = json.loads(resp.text)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            why = resp.reason or ""
        note(resp.status, why)
    return resp


@web.middleware
async def guard(request: web.Request, handler) -> web.StreamResponse:
    """A key is proof enough; what is open without one is open to this machine's own names and pages only."""
    rt, path = request.app[RT], request.path
    cfg, inference = rt.cfg, path.startswith("/v1/")
    if not inference and not path.startswith(("/api/", "/metrics")):
        return await handler(request)
    short = path.removeprefix("/v1/")
    keyed = cfg.server.api_keys if inference else cfg.server.admin_key_env or cfg.server.api_keys
    if not keyed:
        if not known_host(request, cfg):
            return json_error(short, 403, "unknown_host", f"the host name {request.headers['Host'][:100]!r} is not known "
                                                          f"here; add it to server.allowed_hosts")
        if inference and request.method != "GET" and foreign_page(request, cfg):
            return json_error(short, 403, "foreign_origin", "requests from web pages of other sites need a key; without "
                                                            "keys add the site to server.allowed_hosts")
    elif key := bearer(request):
        # Every key counts as right here, also a client's on the dashboard: that one is turned away, but it is no guess.
        right = any([same(key, k) for k in (*cfg.api_keys.values(), *cfg.dashboard_keys)])
        rule = cfg.server.key_guard
        wait, full = request.app[GUESSES].check(rule, request.remote, key, right)
        if full:
            rt.refused(f"{request.remote} sent {rule.max_wrong_keys} wrong keys and is shut out for {rule.block_s:g} s, "
                       f"see key_guard")
        if wait:
            return json_error(short, 429, "too_many_wrong_keys", "too many wrong keys from this address; try again later",
                              {"Retry-After": str(wait)})
    return await handler(request)


def create_app(rt: Runtime) -> web.Application:
    app = web.Application(client_max_size=rt.cfg.server.max_body_mib << 20, middlewares=[note_refusals, guard])
    app[RT], app[GUESSES] = rt, Guesses()

    async def started(_):
        await rt.start()

    async def shutdown(_):
        rt.fail_waiting()

    async def cleanup(_):
        await rt.stop()
        rt.store.close()

    app.on_startup.append(started)
    app.on_shutdown.append(shutdown)
    app.on_cleanup.append(cleanup)
    app.router.add_get("/v1/models", models)
    app.router.add_get("/v1/models/{id:.+}", models)
    app.router.add_post("/v1/{path:.+}", infer)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/connect", connect)
    app.router.add_get("/api/connect/{tool}", connect)
    app.router.add_post("/api/{what:pause|resume}", control)
    app.router.add_post("/api/models/{target:.+}/{what:load|unload}", control)
    app.router.add_post("/api/requests/{target}/{what:cancel}", control)
    app.router.add_get("/metrics", prometheus)
    app.router.add_get("/health", health)
    app.router.add_get("/", page)
    app.router.add_get("/{file}", page)
    return app
