"""Adapters: how each engine loads, unloads and reports a model. Endpoints verified against
Strata Terminal 0.1.78, llama-server build 10715 and whisper-server 1.9.6; see README for the others."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterable
from dataclasses import dataclass, field

import aiohttp

from .config import KEY_ENV, BackendConfig, ModelConfig
from .forms import Form
from .services import Service, ServiceError


class EngineError(RuntimeError):
    pass


class EngineDenied(EngineError):
    """The engine does not accept our key. Trying again does not help."""

    def __init__(self, cfg: BackendConfig):
        super().__init__(f"the engine does not accept the key from {cfg.api_key_env}" if cfg.api_key_env else
                         f"the engine asks for a key; set api_key_env for the backend {cfg.id}")


class EngineBusy(EngineError):
    """The engine is working for a client that did not come through Inferry."""


@dataclass
class Status:
    up: bool | None = None          # None: no usable answer (a timeout), so nothing is known
    loaded: bool | None = None
    busy: bool = False
    denied: str | None = None       # it answers, but not to us


@dataclass
class Live:
    """What the engine says about the request it is running."""
    state: str = "idle"             # idle | reading | generating | transcribing
    prompt_total: int | None = None
    prompt_read: int | None = None
    generated: int | None = None
    tok_s: float | None = None
    audio_total: float | None = None    # seconds of sound
    audio_done: float | None = None
    queued: int = 0
    facts: dict = field(default_factory=dict)


class Engine:
    streams_audio = True            # can answer /v1/audio/... with events while it works

    def __init__(self, cfg: BackendConfig, http: aiohttp.ClientSession, hidden: Iterable[str] = ()):
        self.cfg, self.http = cfg, http
        name = cfg.service.key_env or KEY_ENV.get(cfg.type)
        self.service = Service(cfg.service, {name: cfg.api_key} if name and cfg.api_key else {}, hidden)

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.cfg.api_key}"} if self.cfg.api_key else {}

    def audio_request(self, path: str, form: Form) -> tuple[str, Form]:
        """The path and the form for this engine's own way to take a recording."""
        return path, form

    async def call(self, method: str, path: str, body: dict | None = None, timeout: float = 5) -> tuple[int, object]:
        async with self.http.request(method, self.cfg.url + path, json=body, headers=self.headers(),
                                     timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status == 401:
                raise EngineDenied(self.cfg)
            text = await r.text()
            try:
                return r.status, json.loads(text)
            except ValueError:
                return r.status, text

    # ---- for the runtime

    async def status(self, model: ModelConfig) -> Status:
        try:
            return await self._status(model)
        except aiohttp.ClientConnectorError:
            return Status(up=False, loaded=False)       # nobody listens: no process, no GPU memory
        except EngineDenied as e:
            return Status(up=True, denied=str(e))       # it may well hold GPU memory
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            return Status()

    async def load(self, model: ModelConfig) -> None:
        """Returns once the model is ready to answer."""
        deadline = time.monotonic() + self.cfg.load_timeout_s
        await self._ensure_up(model, deadline)
        try:
            await self._load(model, deadline)
        except (aiohttp.ClientError, TimeoutError) as e:
            raise EngineError(f"load: {type(e).__name__}: {e}".rstrip(": ")) from None
        while (await self.status(model)).loaded is not True:
            if (code := self.service.exit_code()) is not None:
                raise EngineError(f"the server process exited with code {code}")
            self._check_deadline(deadline, "the engine accepted the load but does not report the model as loaded")
            await asyncio.sleep(0.5)

    async def unload(self, model: ModelConfig) -> None:
        """Returns once the engine confirms that the model is gone. EngineBusy: not now, nothing was changed."""
        deadline = time.monotonic() + self.cfg.unload_timeout_s
        try:
            await self._unload(model)
        except aiohttp.ClientConnectorError:
            return
        except (aiohttp.ClientError, TimeoutError) as e:
            raise EngineError(f"unload: {type(e).__name__}: {e}".rstrip(": ")) from None
        while (await self.status(model)).loaded is not False:
            self._check_deadline(deadline, "the engine accepted the unload but still reports the model as loaded")
            await asyncio.sleep(0.3)

    async def live(self, model: ModelConfig) -> Live:
        try:
            return await self._live(model)
        except (EngineDenied, aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            return Live()

    @staticmethod
    def _check_deadline(deadline: float, what: str) -> None:
        if time.monotonic() > deadline:
            raise EngineError(what)

    async def _ensure_up(self, model: ModelConfig, deadline: float) -> None:
        st = await self.status(model)
        if st.up:
            return
        if not self.service.managed:
            if st.up is None:
                return
            raise EngineError(f"the server at {self.cfg.url} is not running")
        try:
            await self.service.start()
        except ServiceError as e:
            raise EngineError(str(e)) from None
        while not (await self.status(model)).up:
            if (code := self.service.exit_code()) is not None:
                raise EngineError(f"the server process exited with code {code}")
            self._check_deadline(deadline, "the server did not come up in time")
            await asyncio.sleep(0.5)

    # ---- per engine

    async def _status(self, model: ModelConfig) -> Status: raise NotImplementedError
    async def _load(self, model: ModelConfig, deadline: float) -> None: raise NotImplementedError
    async def _unload(self, model: ModelConfig) -> None: raise NotImplementedError
    async def _live(self, model: ModelConfig) -> Live: return Live()

    @staticmethod
    def _error_text(body: object) -> str:
        if isinstance(body, dict):
            e = body.get("error", body)
            return str(e.get("message", e) if isinstance(e, dict) else e)[:500]
        return str(body)[:500]


class Strata(Engine):
    """POST /load blocks until READY; POST /unload answers 409 while a request runs or waits."""

    async def _status(self, model):
        code, h = await self.call("GET", "/health")
        if code != 200:
            return Status()
        loaded, busy = bool(h["loaded"]), False
        if loaded:
            _, slots = await self.call("GET", "/slots")
            busy = isinstance(slots, list) and any(s.get("is_processing") for s in slots)
        return Status(up=True, loaded=loaded, busy=busy)

    async def _load(self, model, deadline):
        code, body = await self.call("POST", "/load", {}, timeout=max(1.0, deadline - time.monotonic()))
        if code != 200:
            raise EngineError(self._error_text(body))

    async def _unload(self, model):
        code, body = await self.call("POST", "/unload?wait=5", {}, timeout=self.cfg.unload_timeout_s)
        if code == 409:
            raise EngineBusy("a request is running or queued")
        if code != 200 or not isinstance(body, dict) or body.get("status") not in ("unloaded", "not loaded"):
            raise EngineError(self._error_text(body))

    async def _live(self, model):
        _, m = await self.call("GET", "/metrics")
        x, e, c = m["live"], m.get("engine") or {}, m.get("conversation_cache") or {}
        busy = x["state"] in ("reading", "generating")
        return Live(state=x["state"] if busy else "idle", prompt_total=x.get("prompt_total") or x.get("prompt_tokens"),
                    prompt_read=x.get("prompt_read"), generated=x.get("generated"), tok_s=x.get("tok_s"),
                    queued=x.get("queued") or 0,
                    facts={"context": e.get("context"), "engine": e.get("version"), "drafting": e.get("drafting"),
                           "cache_requests": c.get("requests"), "cache_reused": c.get("requests_reused")})


class LlamaCpp(Engine):
    """llama-server in router mode (--models-preset / --models-dir, with --no-models-autoload)."""

    async def _entry(self, model) -> dict:
        code, body = await self.call("GET", "/models")
        if code != 200:
            raise EngineError(self._error_text(body))
        for m in body["data"]:
            if m["id"] == model.upstream:
                return m.get("status") or {}
        raise EngineError(f"llama-server does not list a model named '{model.upstream}'")

    async def _status(self, model):
        try:
            value = (await self._entry(model)).get("value")
        except EngineDenied:
            raise
        except EngineError:
            return Status(up=True, loaded=False)
        # "sleeping" has released its memory; a "loading" one holds some of it already.
        loaded = {"loaded": True, "unloaded": False, "sleeping": False}.get(value)
        busy = False
        if loaded:
            busy = any(s.get("is_processing") for s in await self._slots(model))
        return Status(up=True, loaded=loaded, busy=busy)

    async def _slots(self, model) -> list:
        async with self.http.get(self.cfg.url + "/slots", params={"model": model.upstream}, headers=self.headers(),
                                 timeout=aiohttp.ClientTimeout(total=5)) as r:
            body = await r.json(content_type=None)
            return body if isinstance(body, list) else []

    async def _load(self, model, deadline):
        await self._entry(model)
        code, body = await self.call("POST", "/models/load", {"model": model.upstream}, timeout=60)
        if code != 200 and "already" not in self._error_text(body):
            raise EngineError(self._error_text(body))
        began = time.monotonic()
        while True:
            st = await self._entry(model)
            if st.get("value") == "loaded":
                return
            if st.get("value") == "unloaded" and (st.get("failed") or time.monotonic() - began > 5):
                raise EngineError(f"llama-server could not load the model (exit code {st.get('exit_code')}); see its log")
            self._check_deadline(deadline, "the model did not load in time")
            await asyncio.sleep(0.5)

    async def _unload(self, model):
        if (await self.status(model)).busy:
            raise EngineBusy("a request is running")
        code, body = await self.call("POST", "/models/unload", {"model": model.upstream}, timeout=60)
        if code != 200 and "not" not in self._error_text(body):       # "model is not running"
            raise EngineError(self._error_text(body))

    async def _live(self, model):
        for s in await self._slots(model):
            if s.get("is_processing"):
                nxt = s.get("next_token") or {}
                nxt = nxt[0] if isinstance(nxt, list) and nxt else nxt
                done = nxt.get("n_decoded") if isinstance(nxt, dict) else None
                return Live(state="generating" if done else "reading", prompt_total=s.get("n_prompt_tokens"),
                            prompt_read=s.get("n_prompt_tokens_processed"), generated=done,
                            facts={"context": s.get("n_ctx")})
        return Live()


class Ollama(Engine):
    async def _status(self, model):
        code, body = await self.call("GET", "/api/ps")
        if code != 200:
            return Status()
        want = {model.upstream, model.upstream + ":latest"}
        return Status(up=True, loaded=any(m.get("name") in want or m.get("model") in want for m in body["models"]))

    async def _load(self, model, deadline):
        code, body = await self.call("POST", "/api/generate", {"model": model.upstream, "keep_alive": -1},
                                     timeout=max(1.0, deadline - time.monotonic()))
        if code != 200:
            raise EngineError(self._error_text(body))

    async def _unload(self, model):
        code, body = await self.call("POST", "/api/generate", {"model": model.upstream, "keep_alive": 0}, timeout=60)
        if code != 200:
            raise EngineError(self._error_text(body))


class OpenAI(Engine):
    """Any OpenAI-compatible server without a load command: loading is starting its service, unloading is stopping it."""

    async def _status(self, model):
        async with self.http.get(self.cfg.url + self.cfg.health_path, headers=self.headers(),
                                 timeout=aiohttp.ClientTimeout(total=5)) as r:
            if r.status == 401:
                raise EngineDenied(self.cfg)
            return Status(up=True, loaded=r.status < 400 or None)

    async def _load(self, model, deadline):
        pass                                             # _ensure_up started it; load() waits for the health check

    async def _unload(self, model):
        try:
            await self.service.stop()
        except ServiceError as e:
            raise EngineError(str(e)) from None


class FasterWhisper(Engine):
    """A server around the faster-whisper library, see README. Its /load and /unload behave like Strata's."""

    async def _health(self) -> dict | None:
        code, h = await self.call("GET", "/health")
        return h if code == 200 and isinstance(h, dict) else None

    async def _status(self, model):
        h = await self._health()
        return Status(up=True, loaded=h["loaded"], busy=h["busy"]) if h else Status()

    async def _load(self, model, deadline):
        code, body = await self.call("POST", "/load", {}, timeout=max(1.0, deadline - time.monotonic()))
        if code != 200:
            raise EngineError(self._error_text(body))

    async def _unload(self, model):
        code, body = await self.call("POST", "/unload", {}, timeout=self.cfg.unload_timeout_s)
        if code == 409:
            raise EngineBusy("a request is running or queued")
        if code != 200:
            raise EngineError(self._error_text(body))

    async def _live(self, model):
        h = await self._health()
        if not h or not h["busy"]:
            return Live()
        return Live(state="transcribing", audio_total=h.get("audio_total"), audio_done=h.get("audio_done"))


class WhisperCpp(OpenAI):
    """whisper-server started with --inference-path /v1/audio/transcriptions. It has no unload command."""

    streams_audio = False

    def audio_request(self, path, form):
        form = form.with_default("language", "auto")     # its own default is English
        if path == "audio/translations":
            form = form.with_default("translate", "true")
        return "audio/transcriptions", form


ENGINES = {"strata": Strata, "llamacpp": LlamaCpp, "ollama": Ollama, "openai": OpenAI,
           "faster-whisper": FasterWhisper, "whispercpp": WhisperCpp}


def create(cfg: BackendConfig, http: aiohttp.ClientSession, hidden: Iterable[str] = ()) -> Engine:
    return ENGINES[cfg.type](cfg, http, hidden)
