"""Ready-made settings for coding tools: which file they go into and what it says. A key is never part of them."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from .config import Config, ModelConfig

KEY = "PASTE_API_KEY_HERE"
KEY_VAR = "INFERRY_API_KEY"
# A request may wait for another model to finish and then for its own to load; the tools give up after 5 minutes.
PATIENCE_MS = 1_800_000


@dataclass(frozen=True)
class Setup:
    url: str                                   # Inferry as the client reaches it, without /v1
    models: list[ModelConfig]                  # the default one first
    keyed: bool

    @property
    def first(self) -> ModelConfig:
        return self.models[0]


def max_output(m: ModelConfig) -> int:
    return m.max_output or min(32000, (m.context or 128000) // 4)


def pretty(data: dict) -> str:
    text = json.dumps(data, indent=2, ensure_ascii=False)
    # Short lists in one line.
    return re.sub(r'\[\s+("[^][{}]*")\s+\]', lambda m: f"[{re.sub(r',\s+', ', ', m[1])}]", text) + "\n"


def opencode(s: Setup) -> str:
    models = {}
    for m in s.models:
        models[m.id] = {"name": m.name, "capabilities": {"tools": True, "input": list(m.modalities), "output": ["text"]}}
        if m.context:
            models[m.id]["limit"] = {"context": m.context, "output": max_output(m)}
    return pretty({
        "$schema": "https://opencode.ai/config.json",
        "model": f"inferry/{s.first.id}",
        "providers": {"inferry": {
            "name": "Inferry", "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"{s.url}/v1", "apiKey": KEY, "headerTimeout": PATIENCE_MS, "chunkTimeout": PATIENCE_MS},
            "models": models}}})


def claude_code(s: Setup) -> str:
    m = s.first
    env = {"ANTHROPIC_BASE_URL": s.url, "ANTHROPIC_AUTH_TOKEN": KEY, "ANTHROPIC_MODEL": m.id}
    # Its helpers ask for other models by these names. All the same one, or the GPU would keep changing models.
    env |= {f"ANTHROPIC_DEFAULT_{family}_MODEL": m.id for family in ("FABLE", "OPUS", "SONNET", "HAIKU")}
    if m.context:
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(m.context)
    env |= {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_output(m)), "API_TIMEOUT_MS": str(PATIENCE_MS),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    return pretty({"env": env})


def codex(s: Setup) -> str:
    m, q = s.first, lambda text: json.dumps(text, ensure_ascii=False)
    lines = [f"model = {q(m.id)}", 'model_provider = "inferry"']
    if m.context:
        lines.append(f"model_context_window = {m.context}")
    lines += ["", "[model_providers.inferry]", 'name = "Inferry"', f"base_url = {q(s.url + '/v1')}", 'wire_api = "responses"']
    if s.keyed:
        lines.append(f"env_key = {q(KEY_VAR)}")
    return "\n".join([*lines, f"stream_idle_timeout_ms = {PATIENCE_MS}", ""])


def qwen_code(s: Setup) -> str:
    def entry(m: ModelConfig) -> dict:
        out = {"timeout": PATIENCE_MS, "samplingParams": {"max_tokens": max_output(m)}}
        if m.context:
            out["contextWindowSize"] = m.context
        if "image" in m.modalities:
            out["modalities"] = {"image": True}
        return {"id": m.id, "name": m.name, "envKey": KEY_VAR, "baseUrl": f"{s.url}/v1", "generationConfig": out}
    return pretty({"env": {KEY_VAR: KEY}, "modelProviders": {"openai": [entry(m) for m in s.models]},
                   "security": {"auth": {"selectedType": "openai"}}, "model": {"name": s.first.id}})


def pi(s: Setup) -> str:
    def entry(m: ModelConfig) -> dict:
        out = {"id": m.id, "name": m.name, "input": [x for x in m.modalities if x in ("text", "image")],
               "maxTokens": max_output(m)}
        return out | ({"contextWindow": m.context} if m.context else {})
    return pretty({"providers": {"inferry": {"name": "Inferry", "baseUrl": f"{s.url}/v1", "api": "openai-completions",
                                             "apiKey": KEY, "models": [entry(m) for m in s.models]}}})


def zed(s: Setup) -> str:
    return pretty({"language_models": {"openai_compatible": {"inferry": {"api_url": f"{s.url}/v1", "available_models": [
        {"name": m.id, "display_name": m.name, "max_tokens": m.context or 128000, "max_output_tokens": max_output(m),
         "capabilities": {"tools": True, "images": "image" in m.modalities}} for m in s.models]}}}})


def other(s: Setup) -> str:
    rows = [("OpenAI-compatible base URL", f"{s.url}/v1"), ("Anthropic-compatible base URL", s.url), ("API key", KEY)]
    for m in s.models:
        size = f", context {m.context}, output {max_output(m)}" if m.context else ""
        rows.append(("Model", f"{m.id}  ({', '.join(m.modalities)}{size})"))
    return "".join(f"{label + ':':<31}{value}\n" for label, value in rows)


@dataclass(frozen=True)
class Tool:
    name: str
    build: Callable[[Setup], str]
    file: str                                  # where the text goes
    note: str
    key: str = f"Put your key in place of {KEY}."
    several: bool = True                       # lists all chosen models, not only the default one


MERGE = "If the file exists, merge these entries into it."
TOOLS = {
    "opencode": Tool("OpenCode", opencode, "~/.config/opencode/opencode.json", MERGE),
    "claude-code": Tool("Claude Code", claude_code, "~/.claude/inferry.json",
                        "Start it with: claude --settings ~/.claude/inferry.json. Without that option Claude Code works "
                        "as before.", several=False),
    "codex": Tool("Codex", codex, "~/.codex/inferry.config.toml",
                  "Start it with: codex --profile inferry. Without that option Codex works as before.",
                  f"The key goes into the environment: export {KEY_VAR}=…", several=False),
    "qwen-code": Tool("Qwen Code", qwen_code, "~/.qwen/settings.json", MERGE),
    "pi": Tool("Pi", pi, "~/.pi/agent/models.json", f"{MERGE} Then choose the model with /model."),
    "zed": Tool("Zed", zed, "~/.config/zed/settings.json", f"{MERGE} Then choose the model in the agent panel.",
                f"Enter the key in Zed's provider settings, or start Zed with {KEY_VAR} set."),
    "other": Tool("Other", other, "", "For tools that are set up in their own window: Cline, Open WebUI and the like."),
}


def chat_models(cfg: Config) -> list[ModelConfig]:
    return [m for m in cfg.models.values() if not cfg.is_speech(m) and "text" in m.modalities]


def export(cfg: Config, tool: str, url: str, wanted: list[str], default: str | None) -> dict:
    """`wanted`: ids of the models to offer, none for all of them. Raises KeyError for an unknown tool or model."""
    known = {m.id: m for m in chat_models(cfg)}
    models = [known[i] for i in wanted] or list(known.values())
    start = known[default] if default else cfg.resolve(None)
    if start in models:
        models.sort(key=lambda m: m is not start)      # stable: the others keep their order
    t, keyed = TOOLS[tool], bool(cfg.server.api_keys)
    key = t.key if keyed else "This server asks for no key: any text will do where one is required."
    return {"name": t.name, "file": t.file, "note": t.note, "key": key,
            "text": t.build(Setup(url.rstrip("/"), models, keyed))}
