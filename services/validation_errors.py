"""422 responses that survive hostile input.

FastAPI copies the rejected value into the error body. Three kinds of input made
that body impossible to send, so the client got a 500 instead of a 422:

* `NaN` / `Infinity` (not valid JSON numbers) -> written as text;
* lone UTF-16 surrogates such as `"\\ud800"` (cannot be encoded as UTF-8) ->
  replaced with U+FFFD;
* absurdly deep nesting (`[[[[...]]]]`) -> echoed only down to `_MAX_DEPTH`
  levels (the recursion used to overflow the stack).

Same shape as FastAPI's own response; only the echoed `input`/`ctx` values are
sanitised. If sanitising still fails, the offending echoed values are dropped
rather than answering 500.
"""

from __future__ import annotations

import math
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


_MAX_DEPTH = 12
_MAX_TEXT = 2000


def _finite(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        return "<nested too deeply>"
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        text = value.encode("utf-8", "replace").decode("utf-8")
        return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "..."
    if isinstance(value, dict):
        return {str(key): _finite(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item, depth + 1) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")[:_MAX_TEXT]
    return value


async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = exc.errors()
    try:
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(_finite(errors))})
    except Exception:  # never let the error reporter itself become a 500
        slim = [
            {"type": str(e.get("type", "value_error")), "loc": [str(x) for x in e.get("loc", ())],
             "msg": str(e.get("msg", "Invalid input"))}
            for e in errors
        ]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(_finite(slim))})


# SQLite integers are 64-bit: an id such as /orders/99999999999999999999 can never exist.
_HUGE_PATH_NUMBER = re.compile(r"/-?\d{19,}(?=/|$)")


async def _out_of_range_handler(_request: Request, _exc: Exception) -> JSONResponse:
    """A number too large for the database (64-bit) that reached a query -> 422, not 500."""
    return JSONResponse(status_code=422, content={"detail": "Number is out of the allowed range"})


async def _bad_text_handler(_request: Request, _exc: Exception) -> JSONResponse:
    """Text SQLite cannot store (e.g. a lone UTF-16 surrogate) -> 422, not 500."""
    return JSONResponse(status_code=422, content={"detail": "Text contains characters that cannot be stored"})


_ESCAPE = re.compile(rb"\\(?:u([0-9a-fA-F]{4})|.)", re.DOTALL)


def has_unpaired_surrogate_escape(body: bytes) -> bool:
    """True if a JSON body contains a `\\uD800`-style escape with no partner.

    Such text cannot be encoded as UTF-8. It used to be accepted, stored in a JSON
    column, and then made every later read of that row answer 500.
    """
    if not re.search(rb"\\u[dD]", body):
        return False
    pending_high = False
    last_end = 0
    for match in _ESCAPE.finditer(body):
        code = match.group(1)
        value = int(code, 16) if code else None
        is_low = value is not None and 0xDC00 <= value <= 0xDFFF
        if pending_high:
            if match.start() != last_end or not is_low:
                return True  # a high surrogate not followed directly by a low one
            pending_high = False  # a proper pair (e.g. an emoji)
        elif is_low:
            return True  # a low surrogate with no high one in front of it
        elif value is not None and 0xD800 <= value <= 0xDBFF:
            pending_high = True
        last_end = match.end()
    return pending_high


class RejectUnpairedSurrogates:
    """Pure ASGI middleware: JSON request bodies with an unpaired surrogate -> 422."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH", "DELETE"):
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        if b"json" not in headers.get(b"content-type", b""):
            return await self.app(scope, receive, send)
        messages, body = [], b""
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        if has_unpaired_surrogate_escape(body):
            response = JSONResponse(
                status_code=422, content={"detail": "Text contains characters that cannot be stored"})
            return await response(scope, receive, send)
        replay = iter(messages)

        async def replayed():
            try:
                return next(replay)
            except StopIteration:
                return await receive()

        return await self.app(scope, replayed, send)


def install(app: FastAPI) -> None:
    app.add_middleware(RejectUnpairedSurrogates)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(OverflowError, _out_of_range_handler)
    app.add_exception_handler(UnicodeEncodeError, _bad_text_handler)

    @app.middleware("http")
    async def _reject_impossible_ids(request: Request, call_next):
        if _HUGE_PATH_NUMBER.search(request.url.path):
            return JSONResponse(status_code=404, content={"detail": "Not found"})
        return await call_next(request)
