"""Reads token counts out of answers as they pass through. Nothing of the content is kept."""

from __future__ import annotations

import json
import time


def _first(d: dict, *keys):
    return next((d[k] for k in keys if isinstance(d.get(k), (int, float))), None)


class UsageReader:
    MAX_JSON = 32 << 20

    def __init__(self, sse: bool):
        self.sse = sse
        self.buf = b""
        self.skip = False
        self.first_token: float | None = None
        self.last_token: float | None = None
        self.deltas = 0
        self.prompt = self.cached = self.output = None
        self.tok_s: float | None = None
        self.failed: str | None = None

    def feed(self, chunk: bytes) -> None:
        if self.skip:
            return
        self.buf += chunk
        if not self.sse:
            if len(self.buf) > self.MAX_JSON:
                self.skip, self.buf = True, b""
            return
        *lines, self.buf = self.buf.split(b"\n")
        for line in lines:
            if line.startswith(b"data:"):
                self._event(line[5:].strip())

    def close(self) -> None:
        if not self.sse and self.buf:
            try:
                self._usage(json.loads(self.buf))
            except (ValueError, RecursionError):
                pass
        self.buf = b""

    def _event(self, data: bytes) -> None:
        if data == b"[DONE]":
            return
        try:
            d = json.loads(data)
        except (ValueError, RecursionError):
            return
        if not isinstance(d, dict):
            return
        choices = d.get("choices")
        delta = choices[0].get("delta") or choices[0].get("text") if choices and isinstance(choices[0], dict) else None
        kind = d.get("type")
        spoke = (any(v for k, v in delta.items() if k != "role") if isinstance(delta, dict) else bool(delta)) \
            or kind == "content_block_delta" or (isinstance(kind, str) and kind.endswith(".delta"))
        if spoke:
            self.last_token = time.monotonic()
            self.first_token = self.first_token or self.last_token
            self.deltas += 1
        if d.get("error") and kind in (None, "error"):
            e = d["error"]
            self.failed = str(e.get("message", "error") if isinstance(e, dict) else e)[:300]
        self._usage(d)

    def _usage(self, d) -> None:
        if not isinstance(d, dict):
            return
        inner = d.get("response") or d.get("message")          # Responses events, Anthropic message_start
        if isinstance(inner, dict):
            self._usage(inner)
        u, t = d.get("usage"), d.get("timings")
        if isinstance(u, dict):
            prompt, output = _first(u, "prompt_tokens", "input_tokens"), _first(u, "completion_tokens", "output_tokens")
            details = u.get("prompt_tokens_details") or u.get("input_tokens_details") or {}
            cached = _first(details, "cached_tokens") if isinstance(details, dict) else None
            if (read := _first(u, "cache_read_input_tokens")) is not None:   # Anthropic counts them beside input_tokens
                cached = read
                prompt = None if prompt is None else prompt + read + (_first(u, "cache_creation_input_tokens") or 0)
            self.prompt = prompt if prompt else self.prompt
            self.cached = cached if cached is not None else self.cached
            self.output = output if output is not None else self.output
        if isinstance(t, dict):
            self.tok_s = _first(t, "predicted_per_second") or self.tok_s
            # llama-server sends these with every answer, but `usage` in a stream only when the client asked for it.
            if self.output is None and (read := _first(t, "prompt_n")) is not None:
                self.cached = _first(t, "cache_n") or 0
                self.prompt, self.output = read + self.cached, _first(t, "predicted_n")

    def numbers(self, sent_at: float) -> dict:
        tok_s = self.tok_s
        if tok_s is None and self.output and self.output > 1 and self.first_token and self.last_token > self.first_token:
            tok_s = (self.output - 1) / (self.last_token - self.first_token)
        return {"ttft_s": self.first_token - sent_at if self.first_token else None, "prompt_tokens": self.prompt,
                "cached_tokens": self.cached, "output_tokens": self.output, "tok_s": tok_s}
