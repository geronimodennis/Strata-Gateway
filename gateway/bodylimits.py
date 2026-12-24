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

The bounded read runs entirely on the PUBLIC aiohttp stream API
(``request.content.read(n)`` — :class:`aiohttp.StreamReader`), so the
per-route bound is enforced by this module and cannot be silently weakened
by an aiohttp internal rename. The earlier implementation lowered the
private ``request._client_max_size`` attribute for the request; when a
future aiohttp dropped or renamed it the guard no-oped and the 64 KiB
unlock/admin limits degraded to the app-wide bound. The manual reader
consults no private attribute at all (security review follow-up,
25 December 2026).
"""
from __future__ import annotations

import asyncio
import json
import re
import urllib.parse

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


#: Chunk size for the bounded stream reader. ``StreamReader.read(n)`` is the
#: PUBLIC aiohttp API and honours the explicit ``n`` regardless of the
#: application-wide ``client_max_size``, so this module is the sole
#: enforcement of a route's bound (security review follow-up, 25 Dec 2026).
_READ_CHUNK = 65536


async def _read_bounded_raw(request, limit: int) -> bytes:
    """Read the request body against ``limit`` through the PUBLIC stream API.

    Returns the raw bytes; raises :class:`BodyTooLarge` as soon as the body
    passes ``limit`` — before buffering further, for Content-Length AND chunked
    bodies alike — and :class:`BodyTimeout` when it does not arrive within
    :data:`BODY_READ_TIMEOUT_S`. No private aiohttp attribute is consulted:
    ``StreamReader.read(n)`` is unaffected by the application bound, so a
    future aiohttp rename cannot silently weaken this route's limit.
    """
    chunks: list = []
    total = 0

    async def _drain():
        nonlocal total
        while True:
            chunk = await request.content.read(_READ_CHUNK)
            if not chunk:
                return
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise BodyTooLarge(limit)

    try:
        await asyncio.wait_for(_drain(), BODY_READ_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise BodyTimeout(limit) from None
    return b"".join(chunks)


#: Content types ``request.post()`` treated as a urlencoded form (an absent
#: content type is urlencoded too); anything else yields an empty mapping.
_URLENCODED_TYPES = ("", "application/x-www-form-urlencoded")


def _parse_urlencoded(raw: bytes, charset: str) -> dict:
    """Parse a urlencoded body: the FIRST value per field name, matching the
    previous ``request.post()`` contract."""
    out: dict = {}
    for key, values in urllib.parse.parse_qs(
            raw.decode(charset, "replace"), keep_blank_values=True).items():
        if key not in out:
            out[key] = values[0]
    return out


_BOUNDARY_RE = re.compile(r'boundary="([^"]+)"|boundary=([^;]+)', re.I)


def _multipart_boundary(content_type: str) -> str:
    """The multipart boundary from a Content-Type header (quoted or bare)."""
    match = _BOUNDARY_RE.search(content_type or "")
    if not match:
        return ""
    return (match.group(1) or match.group(2)).strip()


def _parse_multipart(raw: bytes, boundary: str) -> dict:
    """Parse a buffered multipart/form-data body: the FIRST value per field
    name. A text field decodes to ``str`` (utf-8); a file field (a
    ``filename`` parameter) stays ``bytes`` — matching ``request.post()``.
    An empty dict when the boundary is missing or the body is malformed.
    """
    out: dict = {}
    if not boundary:
        return out
    delim = b"--" + boundary.encode("utf-8")
    for segment in raw.split(delim)[1:]:
        if segment.startswith(b"--"):
            break                           # closing boundary marker
        if segment[:2] == b"\r\n":
            segment = segment[2:]
        elif segment[:1] == b"\n":
            segment = segment[1:]
        head, sep, body = segment.partition(b"\r\n\r\n")
        if not sep:
            head, sep, body = segment.partition(b"\n\n")
            if not sep:
                continue
        name = None
        has_filename = False
        for line in head.split(b"\r\n"):
            low = line.lower()
            if low.startswith(b"content-disposition:"):
                match = re.search(rb'name="([^"]*)"', line, re.I)
                if match:
                    name = match.group(1).decode("utf-8", "replace")
                if b"filename=" in low:
                    has_filename = True
        if body.endswith(b"\r\n"):
            body = body[:-2]
        elif body.endswith(b"\n"):
            body = body[:-1]
        if name is not None and name not in out:
            out[name] = body if has_filename else body.decode("utf-8", "replace")
    return out


async def read_bounded_form(request, limit: int = UNLOCK_MAX_BODY_BYTES) -> dict:
    """Read a URL-encoded or multipart form body against ``limit``.

    Returns the FIRST value per field name. Raises :class:`BodyTooLarge`
    when the body exceeds the bound (refused before buffering past it, for
    Content-Length and chunked bodies alike) and :class:`BodyTimeout` when
    it does not arrive within the read deadline. A content type that is
    neither urlencoded nor multipart yields an empty dict (matching
    ``request.post()``).
    """
    _refuse_by_content_length(request, limit)
    raw = await _read_bounded_raw(request, limit)
    content_type = request.content_type or ""
    if content_type.startswith("multipart/form-data"):
        return _parse_multipart(
            raw, _multipart_boundary(request.headers.get("Content-Type", "")))
    if content_type in _URLENCODED_TYPES:
        return _parse_urlencoded(raw, request.charset or "utf-8")
    return {}


async def read_bounded_json(request, limit: int = ADMIN_JSON_MAX_BYTES):
    """Read a JSON body against ``limit`` and parse it.

    Raises :class:`BodyTooLarge` / :class:`BodyTimeout` like
    :func:`read_bounded_form`; a malformed body raises ``json.JSONDecodeError``
    (a ``ValueError``) for the caller to answer with its own invalid-body
    error. The parsed object is bounded by the byte limit, never by the
    worker's or client's imagination.
    """
    _refuse_by_content_length(request, limit)
    raw = await _read_bounded_raw(request, limit)
    return json.loads(raw)
