"""Stable public identifiers: opaque, deterministic and secret-derived (P0.6).

The public surface never mirrors internal strings. A server label can be a
host name and a backend model id can be a path, and the legacy readable
``server--model`` scheme survived both (percent-encoding hides separators,
not letters). Every public identifier is therefore an opaque token derived
with HMAC-SHA256 from a dedicated persistent local secret:

- Model IDs: ``m_<token>`` over ``("model", server_name, model_id)`` —
  server-qualified (injective across (server, model) pairs) and opaque.
- Server labels: ``s_<token>`` over ``("server", name)`` — public monitoring
  rows never carry the raw server name.
- Tokens are base32 of the first 10 digest bytes (16 lowercase characters,
  no padding). The domain separators make a server label collide-proof
  against a model ID; the registry still rejects duplicate public IDs
  defensively, and canonical IDs never collide with owner-chosen aliases
  (alias resolution happens only after the canonical lookup misses).

Stability (the acceptance gate): the secret is a dedicated local file next
to the config (``<config>.id-secret``, created on first use, independent of
the owner key), so the same (server, model) always yields the same public
ID across restarts, key rotation and hot reloads — and routing resolves it
identically after a restart. Rotating ``api_key`` never changes an ID.

Without a config path (embedded use, tests) a deterministic fallback secret
applies; production always loads or creates the file. Owner-chosen friendly
names live in ``servers[].models[].alias`` and are unaffected.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os

log = logging.getLogger("gateway.ids")

#: Fallback secret for configurations without a source path (tests, embedded
#: use). Production always loads or creates the dedicated secret file.
FALLBACK_SECRET = b"strata-gateway/id-secret/fallback/v1"

#: The dedicated secret file lives next to the config: ``<config>.id-secret``.
SECRET_SUFFIX = ".id-secret"

#: Tokens are base32 of this many digest bytes (16 chars, no padding).
_TOKEN_BYTES = 10


class IdError(ValueError):
    """Raised for malformed identity inputs."""


def secret_path_for(config_path: str) -> str:
    """The dedicated secret file next to the config: ``<config>.id-secret``."""
    return config_path + SECRET_SUFFIX


def _token(secret: bytes, domain: str, *parts: str) -> str:
    message = "\x00".join((domain,) + parts).encode("utf-8")
    digest = hmac.new(secret, message, hashlib.sha256).digest()
    return base64.b32encode(digest[:_TOKEN_BYTES]).decode("ascii").rstrip("=").lower()


def public_id(secret: bytes, server_name: str, model_id: str) -> str:
    """The stable opaque public ID for a (server, model) pair.

    Server-qualified: distinct pairs yield distinct IDs (injective), and the
    token reveals neither the server label nor the backend model id.
    """
    if not server_name:
        raise IdError("empty server name")
    if not model_id:
        raise IdError("empty model id")
    return "m_" + _token(secret, "model", server_name, model_id)


def server_label(secret: bytes, name: str) -> str:
    """The stable opaque public label for a server (P0.6): public monitoring
    rows never carry the raw internal server name."""
    if not name:
        raise IdError("empty server name")
    return "s_" + _token(secret, "server", name)


def worker_revision(secret: bytes, name: str, origin: str,
                    api_key: str | None = None,
                    api_key_env: str | None = None) -> str:
    """The opaque worker-revision token (P1.5 privacy): identifies the worker
    behind a server name WITHOUT revealing its URL, IP, port or credentials.

    Derived from the config-level identity only — name, origin, inline key
    and env-variable NAME. Stable across dashboard refreshes and gateway
    restarts while the config is unchanged (the secret persists); a
    replacement worker (same name, different origin or credentials) yields a
    different token, so stale navigation state is invalidated. ``expected_model``
    and model policy are deliberately excluded: they are guard/routing
    settings, not worker identity. The env-variable VALUE is not part of the
    derivation, so the token stays deterministic across restarts.
    """
    if not name:
        raise IdError("empty server name")
    return "w_" + _token(secret, "worker-rev", name, origin or "",
                         api_key or "", api_key_env or "")


def load_or_create_secret(config_path: str) -> bytes:
    """Read the dedicated persistent secret, creating it on first use.

    Independent of the owner key: key rotation, hot reloads and restarts
    never change it, so public IDs stay stable. A missing file is created
    (32 random bytes, hex-encoded); an unreadable or corrupt file is
    regenerated with a warning — never silently reused, and never written
    twice for the same healthy state. The write is atomic (temp + replace)
    and best-effort restrictive (0600 where the platform supports it).
    """
    path = secret_path_for(config_path)
    secret: bytes | None = None
    try:
        with open(path, "r", encoding="ascii") as fh:
            candidate = bytes.fromhex(fh.read().strip())
        if len(candidate) >= 16:
            secret = candidate
        else:
            log.warning("id secret %s is too short; regenerating", path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        log.warning("id secret %s is unreadable; regenerating", path)
    if secret is not None:
        return secret

    secret = os.urandom(32)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="ascii") as fh:
            fh.write(secret.hex())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError:
        # The directory is not writable: keep running with an in-memory
        # secret (IDs stay stable for this process; warn once, never fail).
        log.warning("id secret %s could not be created; using an in-memory "
                    "secret (IDs will change across restarts)", path)
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return secret