"""Bounded request-body reads (security review, 24 December 2026).

DoS hardening for the surfaces that parse request bodies outside the
inference path: the unauthenticated unlock form and the admin JSON routes.
Every body is refused against a hard byte bound BEFORE it is buffered past
it — an early Content-Length check plus a bounded stream read — and a clean
read deadline keeps a slow-drip client from holding a handler open. The
inference path keeps its own streaming bound in gateway.proxy
(``MAX_REQUEST_BYTES``) and is deliberately untouched: the proxy reads the
body with ``iter_chunked``, which the application-wide bound does not cap,
so valid inference semantics are unchanged.
"""
from __future__ import annotations

import asyncio
import json

from aiohttp import web

#: Gateway-wide request-body bound for the private and single-port
#: listeners. Equal to the inference bound in gateway.proxy (64 MiB): the
#: proxy streams bodies and enforces its own bound, so this bound only caps
#: the app-level helpers below and any future body consumer — it never
#: truncates or changes a valid inference request.
APP_MAX_BODY_BYTES = 64 * 1024 * 1024

#: Hard bound on the unlock form body (URL-encoded or multipart). The form
#: carries one short password field; 64 KiB is generous. The bound is
#: enforced before the body is buffered, for Content-Length and chunked
#: bodies alike.
UNLOCK_MAX_BODY_BYTES = 64 * 1024

#: Hard bound on admin JSON bodies (``/admin/state``, ``/admin/requests-all``
#: and the two worker settings/config adapters). Their payloads are small
#: option objects; 64 KiB is generous.
ADMIN_JSON_MAX_BYTES = 64 * 1024

#: Body-read deadline for the bounded helpers: a slow-drip client cannot
#: hold a handler open longer than this. Inference keeps its own timeouts
#: (connect / first-token / idle) and is never deadline-bound here.
BODY_READ_TIMEOUT_S = 30.0


class BodyTooLarge(Exception):
    """The request body exceeds the hard bound for this route."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"request body exceeds {limit} bytes")
        self.limit = limit


class BodyTimeout(Exception):
    """The request body did not arrive within the read deadline."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"request body read timed out ({BODY_READ_TIMEOUT_S}s)")
        self.limit = limit


def _refuse_by_content_length(request, limit: int) -> None:
    """Reject an oversized body before a single byte is buffered.

    A declared Content-Length over the bound cannot become valid however
    the body streams, so the read is skipped entirely. Chunked bodies carry
    no length and are bounded by the stream readers instead.
    """
    length = request.content_length
    if length is not None and length > limit:
        raise BodyTooLarge(limit)


def _bound_stream(request, limit: int) -> None:
    """Cap aiohttp's own body readers for THIS request.

    ``client_max_size`` is an application-wide setting, but the readers
    honour the per-request attribute at call time (``read``, ``post`` and
    the multipart reader all read it when invoked), so the unlock and admin
    helpers bound their own bodies without touching the app-wide bound the
    inference path relies on. No-op if a future aiohttp renames the
    attribute — the app-wide bound still applies, only weaker.
    """
    if hasattr(request, "_client_max_size"):
        request._client_max_size = limit


async def read_bounded_form(request, limit: int = UNLOCK_MAX_BODY_BYTES) -> dict:
    """Read a URL-encoded or multipart form body against ``limit``.

    Returns the FIRST value per field name. Raises :class:`BodyTooLarge`
    when the body exceeds the bound (refused before buffering past it, for
    Content-Length and chunked bodies alike) and :class:`BodyTimeout` when
    it does not arrive within the read deadline.
    """
    _refuse_by_content_length(request, limit)
    _bound_stream(request, limit)
    try:
        data = await asyncio.wait_for(request.post(), BODY_READ_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise BodyTimeout(limit) from None
    except web.HTTPRequestEntityTooLarge:
        raise BodyTooLarge(limit) from None
    out: dict = {}
    for key, value in data.items():
        if key not in out:
            out[key] = value
    return out


async def read_bounded_json(request, limit: int = ADMIN_JSON_MAX_BYTES):
    """Read a JSON body against ``limit`` and parse it.

    Raises :class:`BodyTooLarge` / :class:`BodyTimeout` like
    :func:`read_bounded_form`; a malformed body raises ``json.JSONDecodeError``
    (a ``ValueError``) for the caller to answer with its own invalid-body
    error. The parsed object is bounded by the byte limit, never by the
    worker's or client's imagination.
    """
    _refuse_by_content_length(request, limit)
    _bound_stream(request, limit)
    try:
        raw = await asyncio.wait_for(request.read(), BODY_READ_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise BodyTimeout(limit) from None
    except web.HTTPRequestEntityTooLarge:
        raise BodyTooLarge(limit) from None
    return json.loads(raw)
