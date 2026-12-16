"""Stable public model IDs: ``{server}--{model}`` with reversible escaping.

Scheme (plan Phase 2):
- Parts percent-encode every character outside ``[A-Za-z0-9._-]`` so the common
  case stays readable (``local--qwen4-iq3-s``).
- Hyphen runs of two or more inside a part become ``%2D`` per hyphen, and a
  leading or trailing hyphen is escaped too. A part therefore never contains
  ``--`` and never starts or ends with ``-``, so a well-formed ID contains
  exactly one ``--`` separator and splitting is unambiguous.
- The mapping is injective, so distinct (server, model) pairs cannot collide;
  :func:`split_public_id` still rejects malformed or ambiguous IDs, and callers
  reject duplicate alias registrations.
"""
from __future__ import annotations

import re

SEPARATOR = "--"
_HEX = re.compile(r"%[0-9A-Fa-f]{2}")


class IdError(ValueError):
    """Raised for malformed or ambiguous public IDs."""


def _quote(ch: str) -> str:
    return "".join(f"%{b:02X}" for b in ch.encode("utf-8"))


def _emit_run(pieces: list, run: int, leading: bool = False, trailing: bool = False) -> None:
    if run == 0:
        return
    if run >= 2 or leading or trailing:
        pieces.extend("%2D" for _ in range(run))
    else:
        pieces.append("-" * run)


def escape_part(part: str) -> str:
    """Encode one part (server name or model ID) for inclusion in a public ID."""
    if not part:
        raise IdError("empty part")
    pieces: list[str] = []
    run = 0
    for ch in part:
        if ch == "-":
            run += 1
            continue
        _emit_run(pieces, run, leading=not pieces)
        run = 0
        if ch.isalnum() or ch in "._":
            pieces.append(ch)
        else:
            pieces.append(_quote(ch))
    _emit_run(pieces, run, trailing=True)
    return "".join(pieces)


def unescape_part(part: str) -> str:
    """Inverse of :func:`escape_part`."""
    out = bytearray()
    i = 0
    while i < len(part):
        if part[i] == "%":
            match = _HEX.match(part, i)
            if match is None:
                raise IdError(f"invalid escape sequence in {part!r}")
            out.append(int(part[i + 1:i + 3], 16))
            i += 3
        else:
            out.extend(part[i].encode("utf-8"))
            i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IdError(f"invalid escape sequence in {part!r}") from exc


def public_id(server_name: str, model_id: str) -> str:
    """Build the stable public ID for a (server, model) pair."""
    return f"{escape_part(server_name)}{SEPARATOR}{escape_part(model_id)}"


def split_public_id(public: str) -> tuple[str, str]:
    """Split a public ID back into ``(server_name, model_id)``. Raises IdError."""
    if not isinstance(public, str):
        raise IdError(f"public ID must be a string, got {type(public).__name__}")
    if SEPARATOR not in public:
        raise IdError(f"public ID {public!r} has no separator")
    if public.count(SEPARATOR) > 1:
        raise IdError(f"public ID {public!r} is ambiguous (more than one separator)")
    name, _, model = public.partition(SEPARATOR)
    if not name or not model:
        raise IdError(f"public ID {public!r} has an empty part")
    try:
        return unescape_part(name), unescape_part(model)
    except IdError:
        raise IdError(f"public ID {public!r} has an invalid escape")
