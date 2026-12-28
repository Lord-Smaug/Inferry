"""Configuration: YAML -> validated dataclasses. Unknown keys are errors, so a typo never turns into a silent default."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("inferry")


class ConfigError(ValueError):
    pass


ENGINE_TYPES = ("strata", "llamacpp", "ollama", "openai", "faster-whisper", "whispercpp")
SERVICE_TYPES = ("none", "process")
# Engines whose one server holds several models and loads them by name.
MULTI_MODEL = ("llamacpp", "ollama")
# Engines without an unload command: Inferry starts and stops their server instead.
BY_SERVICE = ("openai", "whispercpp")
# Speech recognition only: they answer /v1/audio/..., the others do not.
SPEECH = ("faster-whisper", "whispercpp")
# The variable in which an engine itself looks for its key: a server that Inferry starts gets the key there.
KEY_ENV = {"llamacpp": "LLAMA_API_KEY", "strata": "STRATA_API_KEY"}
KEYS_FILE = "keys.env"


@dataclass(frozen=True)
class Policy:
    priority: int = 50
    max_concurrent: int = 1
    grace_s: float = 10
    min_residency_s: float = 60
    linger_s: float = 10
    max_residency_s: float | None = None
    max_queue_wait_s: float = 120
    idle_unload_s: float | None = 600


@dataclass(frozen=True)
class ServiceConfig:
    type: str = "none"
    command: tuple[str, ...] = ()
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    log: str | None = None
    key_env: str | None = None                 # the variable that gives a started process the backend's key
    stop_timeout_s: float = 30


@dataclass(frozen=True)
class BackendConfig:
    id: str
    type: str
    url: str
    api_key_env: str | None = None
    health_path: str = "/health"
    load_timeout_s: float = 900
    unload_timeout_s: float = 120
    stop_service_if_unload_fails: bool = False
    stuck_timeout_s: float | None = 300        # after this long without a sign of life the engine counts as hung
    service: ServiceConfig = field(default_factory=ServiceConfig)
    # The key itself, never from the YAML. Part of the comparison on a reload: a new key is a changed backend.
    api_key: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ModelConfig:
    id: str
    backend: str
    policy: Policy
    upstream: str
    name: str
    aliases: tuple[str, ...] = ()
    gpu: bool = True
    min_free_vram_mib: int = 0
    context: int | None = None
    max_output: int | None = None              # answer limit suggested to clients in their exported settings
    modalities: tuple[str, ...] = ("text",)


@dataclass(frozen=True)
class KeyGuard:
    """When an address that sends wrong keys is shut out, see access.Guesses."""
    max_wrong_keys: int | None = 10            # None or 0: never
    window_s: float = 600                      # within this time
    block_s: float = 600
    count_repeats: bool = False                # whether the same wrong key counts again
    keep_used_keys: bool = True                # a key used from there before goes on working


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 9000
    api_keys: dict[str, str] = field(default_factory=dict)  # name -> environment variable
    admin_key_env: str | None = None
    key_guard: KeyGuard = KeyGuard()
    allowed_hosts: tuple[str, ...] = ()        # more names this server is reached by, see api.known_host
    max_body_mib: int = 128
    max_queue_depth: int = 500
    queue_timeout_s: float | None = None
    stream_keepalive_s: float = 15
    json_keepalive: bool = True
    drain_timeout_s: float = 300               # on SIGTERM: how long running requests may take to finish
    extra_paths: tuple[str, ...] = ()
    data_dir: str = "var"
    history_days: int = 14


# Read once at start: a reload keeps the old values and says so.
FIXED_SERVER_KEYS = ("host", "port", "data_dir", "max_body_mib")


@dataclass(frozen=True)
class Config:
    server: ServerConfig
    backends: dict[str, BackendConfig]
    models: dict[str, ModelConfig]
    default_model: str | None = None
    gpu_index: int = 0
    api_keys: dict[str, str] = field(default_factory=dict, repr=False)   # client name -> the key itself
    admin_key: str | None = field(default=None, repr=False)
    key_names: frozenset[str] = frozenset()    # every variable that holds a key
    missing_keys: tuple[str, ...] = ()

    @property
    def dashboard_keys(self) -> tuple[str, ...]:
        """Any of these opens the dashboard: the admin key, or without one the same keys as for the models."""
        return (self.admin_key,) if self.admin_key else tuple(self.api_keys.values())

    def resolve(self, name: str | None) -> ModelConfig | None:
        if not name:
            name = self.default_model
        if name in self.models:
            return self.models[name]
        return next((m for m in self.models.values() if name in m.aliases), None)

    def is_speech(self, model: ModelConfig) -> bool:
        return self.backends[model.backend].type in SPEECH

    def default_speech_model(self) -> ModelConfig | None:
        return next((m for m in self.models.values() if self.is_speech(m)), None)


def _mapping(raw: Any, where: str) -> dict:
    if raw is not None and not isinstance(raw, dict):
        raise ConfigError(f"{where}: expected a mapping")
    return dict(raw or {})


def _build(cls, raw: Any, where: str, **extra):
    raw = _mapping(raw, where)
    if cls is BackendConfig and "api_key" in raw:
        raise ConfigError(f"{where}.api_key: keys do not belong in this file; put NAME=key into {KEYS_FILE} or the "
                          f"environment, and api_key_env: NAME here")
    known = {f.name: f for f in fields(cls)}
    unknown = set(raw) - set(known)
    if unknown:
        raise ConfigError(f"{where}: unknown keys: {', '.join(sorted(map(str, unknown)))}")
    values = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items()}
    for name, value in values.items():
        kind = str(known[name].type)
        if value is None:
            if "None" not in kind:
                raise ConfigError(f"{where}.{name}: a value is required")
            continue
        numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
        if kind.startswith(("int", "float")):
            if not numeric or value < 0 or (kind.startswith("int") and not isinstance(value, int)):
                raise ConfigError(f"{where}.{name}: expected a non-negative number, got {value!r}")
        elif kind.startswith("bool") and not isinstance(value, bool):
            raise ConfigError(f"{where}.{name}: expected true or false, got {value!r}")
        elif kind.startswith("tuple") and not isinstance(value, tuple):
            raise ConfigError(f"{where}.{name}: expected a list")
        elif kind.startswith("tuple") and not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{where}.{name}: expected a list of strings; put numbers in quotes")
        elif kind.startswith("dict") and not isinstance(value, dict):
            raise ConfigError(f"{where}.{name}: expected a mapping")
        elif kind.startswith("str") and not isinstance(value, str):
            raise ConfigError(f"{where}.{name}: expected a string, got {value!r}")
    try:
        return cls(**values, **extra)
    except TypeError as e:
        raise ConfigError(f"{where}: {e}") from None


def parse(raw: dict, keys: dict[str, str] | None = None) -> Config:
    """`keys`: what the keys file says. The environment goes first."""
    if not isinstance(raw, dict):
        raise ConfigError("the config must be a mapping")
    unknown = set(raw) - {"server", "scheduler", "backends", "models", "default_model", "gpu_index", "keys_file"}
    if unknown:
        raise ConfigError(f"unknown sections: {', '.join(sorted(unknown))}")
    policy_keys = {f.name for f in fields(Policy)}
    given = _mapping(raw.get("server"), "server")
    guard = _build(KeyGuard, given.pop("key_guard", None), "server.key_guard")
    server = _build(ServerConfig, given, "server", key_guard=guard)
    if server.port > 65535:
        raise ConfigError("server.port: expected a number up to 65535")
    gpu_index = raw.get("gpu_index", 0)
    if type(gpu_index) is not int or gpu_index < 0:
        raise ConfigError("gpu_index: expected a non-negative number")
    names: dict[str, str | None] = {}

    def secret(name: str | None) -> str | None:
        if name is None:
            return None
        if not isinstance(name, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name):
            raise ConfigError(f"api_keys, admin_key_env and api_key_env take the name of a key, like INFERRY_API_KEY; "
                              f"the key itself goes into {KEYS_FILE}")      # not quoted: it may be a key
        names[name] = os.environ.get(name) or (keys or {}).get(name) or None
        return names[name]

    defaults = _mapping(raw.get("scheduler"), "scheduler")
    _build(Policy, defaults, "scheduler")

    backends: dict[str, BackendConfig] = {}
    for bid, b in _mapping(raw.get("backends"), "backends").items():
        b = _mapping(b, f"backends.{bid}")
        service = _build(ServiceConfig, b.pop("service", None), f"backends.{bid}.service")
        be = _build(BackendConfig, b, f"backends.{bid}", id=bid, service=service)
        if be.type not in ENGINE_TYPES:
            raise ConfigError(f"backends.{bid}.type: expected one of {', '.join(ENGINE_TYPES)}")
        if not be.url.startswith(("http://", "https://")):
            raise ConfigError(f"backends.{bid}.url: expected an http(s) address")
        if service.type not in SERVICE_TYPES:
            raise ConfigError(f"backends.{bid}.service.type: expected one of {', '.join(SERVICE_TYPES)}")
        if service.type == "process" and not service.command:
            raise ConfigError(f"backends.{bid}.service: type process needs 'command'")
        if service.key_env and (service.type != "process" or not be.api_key_env):
            raise ConfigError(f"backends.{bid}.service.key_env: only for a process, together with the backend's api_key_env")
        if be.stop_service_if_unload_fails and service.type == "none":
            raise ConfigError(f"backends.{bid}: stop_service_if_unload_fails needs a service")
        backends[bid] = BackendConfig(**{**be.__dict__, "url": be.url.rstrip("/"), "api_key": secret(be.api_key_env)})

    models: dict[str, ModelConfig] = {}
    taken: set[str] = set()
    if not isinstance(raw.get("models") or [], list):
        raise ConfigError("models: expected a list")
    for m in raw.get("models") or []:
        m = _mapping(m, "models: every model")
        mid = m.get("id")
        if not isinstance(mid, str) or not mid:
            raise ConfigError("models: every model needs an 'id'")
        if not isinstance(m.get("backend"), str):
            raise ConfigError(f"models.{mid}.backend: expected the name of a backend")
        own = {k: m.pop(k) for k in list(m) if k in policy_keys}
        policy = _build(Policy, {**defaults, **own}, f"models.{mid}")
        if policy.max_concurrent < 1:
            raise ConfigError(f"models.{mid}.max_concurrent: must be at least 1")
        m.setdefault("upstream", mid)
        m.setdefault("name", mid)
        if m["backend"] in backends and backends[m["backend"]].type in SPEECH:
            m.setdefault("modalities", ["audio"])
        model = _build(ModelConfig, m, f"models.{mid}", policy=policy)
        if model.backend not in backends:
            raise ConfigError(f"models.{mid}: unknown backend '{model.backend}'")
        for n in (mid, *model.aliases):
            if n in taken:
                raise ConfigError(f"models.{mid}: the name '{n}' is used twice")
            taken.add(n)
        be = backends[model.backend]
        if model.gpu and be.type in BY_SERVICE and be.service.type == "none":
            raise ConfigError(f"models.{mid}: a plain '{be.type}' backend has no unload command; give it a service to "
                              f"start and stop, or set gpu: false")
        models[mid] = model
    if not models:
        raise ConfigError("models: at least one model is required")
    for bid, be in backends.items():
        if be.type not in MULTI_MODEL and sum(m.backend == bid and m.gpu for m in models.values()) > 1:
            raise ConfigError(f"backends.{bid}: a {be.type} server holds one model; add a backend per model")
    default = raw.get("default_model")
    if default is not None and (not isinstance(default, str) or default not in taken):
        raise ConfigError(f"default_model: unknown model '{default}'")
    admin_key = secret(server.admin_key_env)
    api_keys = {client: key for client, name in server.api_keys.items() if (key := secret(name))}
    return Config(server, backends, models, default, gpu_index, api_keys, admin_key,
                  key_names=frozenset(names), missing_keys=tuple(n for n, k in names.items() if not k))


def read_keys(path: Path) -> dict[str, str]:
    """NAME=key lines. Messages never quote a line: it may hold a key."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        if path.stat().st_mode & 0o077:
            log.warning("%s can be read by other users of this machine: chmod 600 %s", path, path)
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read {path}: {getattr(e, 'strerror', None) or 'it is not text'}") from None
    keys = {}
    for i, line in enumerate(lines, 1):
        if not (line := line.strip()) or line.startswith("#"):
            continue
        name, eq, value = line.partition("=")
        if not eq or not name.strip().isidentifier():
            raise ConfigError(f"{path}, line {i}: expected NAME=key")
        value = value.strip()
        keys[name.strip()] = value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value
    return keys


def load(path: str | Path) -> Config:
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: {e}") from None
    given = raw.get("keys_file") if isinstance(raw, dict) else None
    if given is not None and not isinstance(given, str):
        raise ConfigError("keys_file: expected a path")
    folder = Path(path).resolve().parent
    file = folder / (given or KEYS_FILE)
    cfg = parse(raw, read_keys(file) if given or file.exists() else {})
    if cfg.missing_keys:
        raise ConfigError(f"no key found for {', '.join(cfg.missing_keys)}: neither in the environment nor in {file}")

    def local(p: str) -> str:
        return str(folder / Path(p).expanduser())
    # Paths of an engine count from the config file, wherever Inferry itself was started.
    return replace(cfg, backends={i: replace(b, service=replace(b.service, cwd=local(b.service.cwd or "."),
                                                                log=b.service.log and local(b.service.log)))
                                  for i, b in cfg.backends.items()})
