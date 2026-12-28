"""multipart/form-data requests: a recording and its options. Kept in memory only, never written to disk."""

from __future__ import annotations

import re
from dataclasses import dataclass

import aiohttp
from aiohttp import web


class FormError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Field:
    name: str
    data: bytes
    filename: str | None = None
    content_type: str | None = None


@dataclass(frozen=True)
class Form:
    fields: tuple[Field, ...]

    @classmethod
    async def read(cls, request: web.Request, limit: int) -> Form:
        too_big = FormError(f"the request is larger than {limit >> 20} MiB", 413)
        if (request.content_length or 0) > limit:
            raise too_big
        found, total = [], 0
        try:
            async for part in await request.multipart():
                if not isinstance(part, aiohttp.BodyPartReader):
                    raise FormError("nested multipart parts are not supported")
                if not part.name:
                    raise FormError("a part of the form has no name")
                data = bytearray()
                while chunk := await part.read_chunk(1 << 18):
                    total += len(chunk)
                    if total > limit:
                        raise too_big
                    data += chunk
                found.append(Field(part.name, bytes(data), part.filename, part.headers.get("Content-Type")))
        except FormError:
            raise
        except (ValueError, RuntimeError, AssertionError, aiohttp.ClientError) as e:
            raise FormError(f"the form cannot be read: {e}") from None
        return cls(tuple(found))

    def get(self, name: str, default: str | None = None) -> str | None:
        """The text of a field."""
        for f in self.fields:
            if f.name == name and f.filename is None:
                return f.data.decode(errors="replace").strip()
        return default

    def has_file(self, name: str) -> bool:
        return any(f.name == name and f.filename is not None for f in self.fields)

    def with_value(self, name: str, value: str) -> Form:
        return Form((*(f for f in self.fields if f.name != name), Field(name, value.encode())))

    def with_default(self, name: str, value: str) -> Form:
        return self if self.get(name) else self.with_value(name, value)

    def encode(self) -> aiohttp.FormData:
        out = aiohttp.FormData(default_to_multipart=True)
        for f in self.fields:
            if f.filename is None:
                out.add_field(f.name, f.data.decode(errors="replace"))
            else:
                # Only the extension goes on: the name itself is the client's business.
                ext = re.search(r"\.[A-Za-z0-9]{1,8}$", f.filename)
                out.add_field(f.name, f.data, filename="audio" + (ext[0] if ext else ""),
                              content_type=f.content_type or "application/octet-stream")
        return out
