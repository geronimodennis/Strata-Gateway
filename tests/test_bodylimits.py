"""Bounded request-body reader tests (security review follow-up, 25 Dec 2026).

Unit-level coverage of ``gateway.bodylimits``: the readers enforce their route
bound through the PUBLIC aiohttp stream API (``request.content.read(n)``) and
consult NO private attribute, so an aiohttp internal rename cannot silently
weaken the 64 KiB unlock/admin limits. The end-to-end 413 behaviour lives in
``tests/test_auth.py``; these tests pin the parser semantics and the
independence of the bound from ``request._client_max_size``.
"""
import asyncio

import pytest

from gateway.bodylimits import (BodyTimeout, BodyTooLarge, _parse_multipart,
                                _parse_urlencoded, read_bounded_form,
                                read_bounded_json)


class _Stream:
    """Minimal ``aiohttp.StreamReader`` stand-in: ``read(n)`` returns up to n
    bytes and ``b""`` past the end."""

    def __init__(self, raw: bytes):
        self._raw = raw
        self._pos = 0

    async def read(self, n: int = -1) -> bytes:
        if self._pos >= len(self._raw):
            return b""
        if n is None or n < 0:
            chunk = self._raw[self._pos:]
            self._pos = len(self._raw)
            return chunk
        chunk = self._raw[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


class _SlowStream:
    """Never reaches EOF — used to exercise the read deadline."""

    async def read(self, n: int = -1) -> bytes:
        await asyncio.sleep(0.05)
        return b"x" * 4096


class FakeBodyRequest:
    """Minimal request surface for the bounded readers. It deliberately
    carries NO ``_client_max_size`` attribute, so any enforcement must come
    from the public stream API alone."""

    def __init__(self, raw: bytes, content_type: str = "", charset=None,
                 content_length=None, stream=None):
        self.content = stream if stream is not None else _Stream(raw)
        self.content_type = content_type
        self.charset = charset
        self.content_length = content_length
        self.headers = {"Content-Type": content_type} if content_type else {}


# --- the bound is independent of the private aiohttp attribute ----------------

async def test_bounded_json_enforces_limit_without_client_max_size():
    """A valid JSON body parses; an oversized one is refused — with no
    ``_client_max_size`` attribute on the request at all."""
    req = FakeBodyRequest(b'{"a": 1}', content_type="application/json",
                          content_length=8)
    assert await read_bounded_json(req, 64) == {"a": 1}
    big = FakeBodyRequest(b'{"a": "' + b"x" * 100 + b'"}',
                          content_type="application/json", content_length=None)
    with pytest.raises(BodyTooLarge):
        await read_bounded_json(big, 64)


async def test_bounded_form_refuses_chunked_oversized_body():
    """A chunked urlencoded body (no Content-Length) over the bound is refused
    by the stream reader, not by a Content-Length pre-check."""
    req = FakeBodyRequest(b"api_key=" + b"k" * 200,
                          content_type="application/x-www-form-urlencoded",
                          charset="utf-8", content_length=None)
    with pytest.raises(BodyTooLarge):
        await read_bounded_form(req, 64)


async def test_read_deadline_raises_body_timeout(monkeypatch):
    """A slow-drip body that does not arrive within the read deadline is
    refused with ``BodyTimeout``."""
    from gateway import bodylimits
    monkeypatch.setattr(bodylimits, "BODY_READ_TIMEOUT_S", 0.1)
    req = FakeBodyRequest(b"", stream=_SlowStream(),
                          content_type="application/json", content_length=None)
    with pytest.raises(BodyTimeout):
        await read_bounded_json(req, 64 * 1024)


# --- form parser semantics (match request.post()) ----------------------------

async def test_valid_multipart_form_parses():
    """A valid multipart unlock body parses to the field mapping the unlock
    handler consumes."""
    raw = (b"--bnd\r\nContent-Disposition: form-data; name=\"api_key\"\r\n\r\n"
           b"test-owner-key\r\n--bnd--\r\n")
    req = FakeBodyRequest(raw, content_type="multipart/form-data; boundary=bnd",
                          charset=None, content_length=len(raw))
    assert await read_bounded_form(req, 64 * 1024) == {"api_key": "test-owner-key"}


async def test_chunked_multipart_oversized_refused():
    raw = (b"--bnd\r\nContent-Disposition: form-data; name=\"api_key\"\r\n\r\n"
           + b"k" * 200 + b"\r\n--bnd--\r\n")
    req = FakeBodyRequest(raw, content_type="multipart/form-data; boundary=bnd",
                          charset=None, content_length=None)
    with pytest.raises(BodyTooLarge):
        await read_bounded_form(req, 64)


def test_urlencoded_keeps_first_value_per_key():
    assert _parse_urlencoded(b"a=1&a=2&b=", "utf-8") == {"a": "1", "b": ""}


def test_multipart_parses_text_and_file_fields():
    """Text fields decode to ``str``; a file field (``filename``) stays
    ``bytes`` — matching ``request.post()``."""
    raw = (b"--bnd\r\nContent-Disposition: form-data; name=\"api_key\"\r\n\r\n"
           b"secret\r\n"
           b"--bnd\r\nContent-Disposition: form-data; name=\"f\"; "
           b"filename=\"x\"\r\n\r\n"
           b"\x00\x01\r\n"
           b"--bnd--\r\n")
    out = _parse_multipart(raw, "bnd")
    assert out["api_key"] == "secret"
    assert out["f"] == b"\x00\x01"


def test_multipart_without_boundary_is_empty():
    assert _parse_multipart(b"--bnd\r\n\r\nx\r\n--bnd--\r\n", "") == {}
