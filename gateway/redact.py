"""Server-side infrastructure redaction (owner directive, 20 December 2026).

All upstream Strata server addresses, credentials and routing details are
private server-side implementation details. Clients — anonymous dashboard
users, authenticated dashboard users, administrators, AI clients, API
consumers and monitoring clients — interact exclusively with the Strata
Gateway through opaque identifiers and approved logical display names; they
never see an upstream address, hostname, port, URL, credential, internal
filesystem path or raw upstream exception.

This module is the single masking helper that client-facing payloads pass
infrastructure-bearing strings through before they leave the gateway:

- gateway-generated diagnostics (``last_error``, reload problems, worker
  settings failures) — raw exceptions are logged server-side and masked here;
- upstream ERROR bodies relayed by the transparent proxy (isolation takes
  precedence over byte-exact forwarding of a failure);
- relayed worker metadata that may carry references (worker settings).

It is deliberately NOT applied to inference content: ordinary user-authored
text, model-generated answers, code snippets and unrelated URLs stay intact
(distinguish application content from infrastructure metadata). The masks
are fixed tokens — no encoding, encryption or obfuscation is used; the value
is absent from the payload, not merely hidden.

Server-aware replacement (owner directive, 20 December 2026): when the
configured worker registry can reliably identify the worker an infrastructure
reference belongs to, the reference is replaced with that worker's safe
display name instead of the generic mask; otherwise the reference becomes
:data:`REDACTED`. The address -> name directory lives exclusively server-side
(:class:`ServerDirectory`), is rebuilt from the live configuration at every
publication (hot reload, worker replacement and admission revisions stay
consistent), and its display names are validated: an address-based configured
name never replaces an address — it falls back to the opaque worker label.
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

#: scheme://host[:port]/... — a full upstream URL; masked whole. Brackets are
#: part of the URL (bracketed IPv6 hosts), so only whitespace, quotes and a
#: closing paren end the match.
_URL = re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s'\")]+", re.IGNORECASE)
#: IPv4 dotted quad, with or without an explicit :port.
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\b")
#: Bracketed IPv6 literal, with or without an explicit :port. A bracketed
#: IPv6 literal always contains at least one colon, so JSON array indices
#: (``servers[0]``) are not masked.
_IPV6_BRACKETED = re.compile(r"\[[0-9a-fA-F:]*:[0-9a-fA-F:]*\](?::\d{1,5})?")
#: Bare IPv6 literals (with or without an explicit :port). Every form must
#: contain at least two colon-separated groups (or a ``::`` compression), so
#: ordinary ``word:word`` diagnostics are not masked; the trailing assertion
#: requires the literal not to run into further hex/colon/port characters.
_IPV6_BARE = re.compile(
    r"\b(?:[0-9a-fA-F]{1,4}:){1,7}[0-9a-fA-F]{1,4}(?::\d{1,5})?"
    r"(?![0-9a-fA-F:.])"                                        # full form
    r"|\b(?:[0-9a-fA-F]{1,4}:){1,6}:(?:[0-9a-fA-F]{1,4})"
    r"(?::[0-9a-fA-F]{1,4})*(?::\d{1,5})?(?![0-9a-fA-F:.])"     # mid ::
    r"|\b(?:[0-9a-fA-F]{1,4}:){1,7}:(?::\d{1,5})?"
    r"(?![0-9a-fA-F:.])"                                        # trailing ::
    r"|(?<![\w:]):(?::[0-9a-fA-F]{1,4})+(?::\d{1,5})?"
    r"(?![0-9a-fA-F:.])")                                       # leading ::
#: A hostname (or localhost) carrying an explicit :port. Dot-separated labels
#: are optional so dotless service names (``strata:8081``) are masked too.
_HOST_PORT = re.compile(
    r"\b(?:localhost|[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)"
    r"(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)*:(\d{1,5})\b",
    re.IGNORECASE)
#: A bare dotted hostname without a port (``worker.internal``). Scoped to a
#: final label of two or more purely alphabetic characters, so common words
#: ("e.g."), version strings ("0.1.80", "mock-0.1", "v0.2.32-19") and model
#: names with digit labels are not masked — only real infrastructure names.
_HOST_NAME = re.compile(
    r"\b[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9][a-z0-9\-]*)*\.[a-z]{2,}\b",
    re.IGNORECASE)
#: The aiohttp connect-failure tuple form ('192.0.2.10', 8081) — the bare
#: port left after the IPv4 rule must not survive on its own.
_HOST_PORT_TUPLE = re.compile(r"\(\s*'[^']*'\s*,\s*\d{1,5}\s*\)")
#: An explicit port assignment in a diagnostic ("port=8081", "port: 8081") —
#: the ConnectionKey repr form carries the port separately from the host.
#: The port is a capture group so server-aware replacement can resolve it.
_PORT_ASSIGN = re.compile(r"\b(port\s*[=:]\s*)(\d{1,5})\b", re.IGNORECASE)
#: An absolute Windows filesystem path ("C:\Users\John\config.json") — an
#: internal implementation detail, never client-facing.
_WINDOWS_PATH = re.compile(r"\b[A-Za-z]:\\[^\s'\"]*")
#: A POSIX absolute filesystem path ("/home/joe/strata/gateway.json") —
#: scoped to at least two path segments so ordinary slash-joined words are
#: not masked.
_POSIX_PATH = re.compile(r"/(?:[\w.\-]+/){1,}[\w.\-]+")
#: An authorization header line ("Authorization: Bearer secret-value") —
#: replaced whole: the header itself is an implementation detail. The value
#: run is a sequence of credential-shaped tokens so punctuation ends it.
_AUTH_HEADER = re.compile(
    r"\bauthorization\s*:\s*\S*(?:\s+[A-Za-z0-9._~+/=\-]+)*", re.IGNORECASE)
#: A bare bearer token value ("Bearer secret-value").
_BEARER_TOKEN = re.compile(r"\bbearer\s+[A-Za-z0-9._~+/\-]{4,}", re.IGNORECASE)
#: A bare basic-credential value ("Basic dGVzOnBhc3M=").
_BASIC_TOKEN = re.compile(r"\bbasic\s+[A-Za-z0-9._~+/=:\-]{4,}", re.IGNORECASE)

#: The fixed mask token. Deterministic: the same input always masks the same.
MASK = "***"

#: The generic fallback when an infrastructure reference cannot be reliably
#: attributed to a configured worker (owner directive, 20 December 2026).
REDACTED = "[redacted]"


def mask_infrastructure(text: str, safe: frozenset[str] = frozenset()) -> str:
    """Replace upstream infrastructure references in ``text`` with the fixed
    mask: full URLs, IPv4/IPv6 literals (with or without ports), host:port
    pairs, bare hostnames and the aiohttp connect-failure tuple form.
    Applied to diagnostic strings only — never to inference content.

    ``safe`` holds strings that pass through untouched even when they look
    like infrastructure (the reviewed worker-settings field vocabulary:
    ``sampling.temperature`` is a setting name, not a hostname)."""
    if text.strip() in safe:
        return text
    text = _URL.sub(MASK, text)
    text = _IPV4.sub(MASK, text)
    text = _IPV6_BRACKETED.sub(MASK, text)
    text = _IPV6_BARE.sub(MASK, text)
    text = _HOST_PORT_TUPLE.sub(MASK, text)
    text = _HOST_PORT.sub(MASK, text)
    text = _HOST_NAME.sub(MASK, text)
    text = _PORT_ASSIGN.sub(r"\1" + MASK, text)
    text = _WINDOWS_PATH.sub(MASK, text)
    text = _POSIX_PATH.sub(MASK, text)
    text = _AUTH_HEADER.sub(MASK, text)
    text = _BEARER_TOKEN.sub(MASK, text)
    text = _BASIC_TOKEN.sub(MASK, text)
    return text


def mask_infrastructure_obj(obj, safe: frozenset[str] = frozenset()):
    """Recursively mask infrastructure references in a JSON-like structure
    (strings inside dicts and lists). Returns a new structure; the input is
    never mutated. Numbers, booleans and null pass through unchanged.
    ``safe`` strings pass through untouched (see :func:`mask_infrastructure`)."""
    if isinstance(obj, str):
        return mask_infrastructure(obj, safe)
    if isinstance(obj, dict):
        return {k: mask_infrastructure_obj(v, safe) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_infrastructure_obj(v, safe) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# Server-aware replacement (owner directive, 20 December 2026).
#
# When the configured worker registry can reliably identify the worker an
# infrastructure reference belongs to, the reference is replaced with that
# worker's safe display name; otherwise it becomes :data:`REDACTED`. The
# directory below is built exclusively server-side from the live
# configuration and is rebuilt at every publication, so hot reloads, worker
# replacement and admission revisions never observe a stale mapping.


def normalize_origin(origin: str):
    """``(scheme, host, port, path)`` for a configured origin, mirroring the
    config normalization (lowercase host, explicit default port, path
    without a trailing slash). ``None`` when the origin cannot be parsed."""
    try:
        parsed = urlparse(origin)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return scheme, host, port, (parsed.path or "").rstrip("/")


def split_host_port(value: str):
    """Split an infrastructure reference into ``(host, port | None)``.

    Handles ``host:port``, ``[v6]:port``, bare IPv6 (with and without a
    port — the trailing digit groups of an IPv6 literal are not mistaken for
    a port), bare IPv4 and bare hostnames. The host is lowercased."""
    value = value.strip()
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = int(rest[1:]) if rest[:1] == ":" and rest[1:].isdigit() else None
        return host.lower(), port
    host, sep, port_s = value.rpartition(":")
    if sep and port_s.isdigit():
        try:
            ipaddress.ip_address(host)          # bare IPv6 followed by :port
            return host.lower(), int(port_s)
        except ValueError:
            pass
        try:
            ipaddress.ip_address(value)         # IPv6 whose last group is digits
            return value.lower(), None
        except ValueError:
            pass
        return host.lower(), int(port_s)        # hostname:port
    return value.lower(), None


_HOSTNAME_SHAPE = re.compile(
    r"^[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)*\.[a-z]{2,}$", re.IGNORECASE)


def is_infrastructure_like_name(name: str,
                                origin_hosts=frozenset()) -> bool:
    """True when a configured server name carries infrastructure itself and
    must not become a client-facing display name (owner directive).

    Unsafe: URL/connection strings, host:port pairs, bare IPv6 literals,
    IPv4/IPv6 literals, bare port numbers, names equal to a configured
    upstream host, and hostname/FQDN shapes. Approved logical labels such
    as ``strata-ally`` or ``strata-zf13`` pass through."""
    if not name or not name.strip():
        return True
    name = name.strip()
    if "://" in name:
        return True                       # URL / connection string
    if ":" in name:
        return True                       # host:port or bare IPv6 literal
    if name.isdigit():
        return True                       # a bare port number
    try:
        ipaddress.ip_address(name)
        return True                       # IPv4 / IPv6 literal
    except ValueError:
        pass
    if name.lower() in origin_hosts:
        return True                       # the name IS a configured upstream host
    if "." in name and _HOSTNAME_SHAPE.match(name):
        return True                       # hostname / FQDN shape
    return False


class ServerDirectory:
    """Server-side address -> display-name directory (owner directive).

    Built from the live configuration's servers: each entry carries its
    internal name, origin and SAFE display name (the configured logical
    label, or the opaque worker label when the name itself carries
    infrastructure — an address is never replaced by another address).

    Resolution priority (the audit's order):

    1. exact configured origin match (scheme, host, port, path; an origin
       with a path prefix also matches deeper worker routes),
    2. exact hostname-or-IP + port match,
    3. unique configured hostname-or-IP match,
    4. the known originating worker from the request context, when its
       origin is consistent with the reference,
    5. ``None`` — the caller substitutes :data:`REDACTED`.

    A worker is never identified by its port alone; ambiguous identities are
    never guessed; the original infrastructure value is never exposed as a
    fallback. All mappings live exclusively server-side."""

    def __init__(self, entries=()):
        #: (scheme, host, port, path) -> [display, ...]
        self._origin: dict[tuple[str, str, int, str], list[str]] = {}
        #: (host, port) -> [display, ...]
        self._hostport: dict[tuple[str, int], list[str]] = {}
        #: host -> [display, ...]
        self._host: dict[str, list[str]] = {}
        #: internal name -> (host, port) of the configured origin
        self._origin_host: dict[str, tuple[str, int]] = {}
        #: internal name -> safe display name
        self._display: dict[str, str] = {}
        for name, origin, display in entries:
            parsed = normalize_origin(origin)
            if parsed is None:
                continue
            scheme, host, port, path = parsed
            self._display[name] = display
            self._origin_host[name] = (host, port)
            self._origin.setdefault((scheme, host, port, path), []).append(display)
            self._hostport.setdefault((host, port), []).append(display)
            self._host.setdefault(host, []).append(display)

    def __bool__(self) -> bool:
        return bool(self._display)

    def _context_display(self, context) -> str | None:
        return self._display.get(context) if context is not None else None

    def label_for_url(self, url: str, context=None):
        """Rule 1 (+ rule 2 fallback): resolve a full upstream URL."""
        try:
            parsed = urlparse(url)
            scheme = (parsed.scheme or "").lower()
            host = (parsed.hostname or "").lower()
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError:
            return None
        if not host:
            return None
        path = parsed.path or ""
        matches: list[tuple[str, str]] = []       # (entry path, display)
        for (s, h, p, pa), displays in self._origin.items():
            if s != scheme or h != host or p != port:
                continue
            if pa == "" or path == pa or path.startswith(pa + "/"):
                for display in displays:
                    matches.append((pa, display))
        if matches:
            deepest = max(len(pa) for pa, _ in matches)
            tier = {d for pa, d in matches if len(pa) == deepest}
            if len(tier) == 1:
                return next(iter(tier))
            context_display = self._context_display(context)
            if context_display in tier:
                return context_display
            return None
        return self.label_for_host_port(host, port, context)

    def label_for_host_port(self, host: str, port: int, context=None):
        """Rule 2 (+ rule 4): resolve an exact host:port reference."""
        candidates = self._hostport.get((host, port))
        unique = set(candidates) if candidates else set()
        if len(unique) == 1:
            return next(iter(unique))
        context_display = self._context_display(context)
        if context_display is not None:
            if context_display in unique:
                return context_display
            origin_host = self._origin_host.get(context)
            if origin_host is not None and origin_host[0] == host:
                return context_display          # host consistent with context
        return None

    def label_for_host(self, host: str, context=None):
        """Rule 3 (+ rule 4): resolve a bare hostname or IP reference."""
        candidates = self._host.get(host)
        unique = set(candidates) if candidates else set()
        if len(unique) == 1:
            return next(iter(unique))
        context_display = self._context_display(context)
        if context_display is not None:
            origin_host = self._origin_host.get(context)
            if origin_host is not None and origin_host[0] == host:
                return context_display
        return None

    def label_for_port(self, port: int, context=None):
        """Rule 4 only: a bare port never identifies a worker alone."""
        context_display = self._context_display(context)
        if context_display is None:
            return None
        origin_host = self._origin_host.get(context)
        if origin_host is not None and origin_host[1] == port:
            return context_display
        return None


class ErrorSanitizer:
    """One published revision's server-aware sanitization bundle.

    Carries the address -> name directory and the configured secret values
    (owner key and worker credentials) so every client-facing error surface
    sanitizes consistently. Built by the registry at publication and handed
    to the proxy per request; never serialized to any client."""

    def __init__(self, directory: ServerDirectory, secrets=()):
        self._directory = directory
        self._secrets = tuple(sorted({s for s in secrets if s}, key=len,
                                     reverse=True))

    def text(self, value: str, context=None, safe=frozenset()) -> str:
        return classify_infrastructure(value, self._directory, context,
                                       self._secrets, safe)

    def obj(self, value, context=None, safe=frozenset()):
        return classify_infrastructure_obj(value, self._directory, context,
                                           self._secrets, safe)


def _replace_secrets(text: str, secrets) -> str:
    """Replace exact configured credential values wherever they appear.

    Word-boundary lookarounds keep ordinary prose intact; secrets are applied
    after the infrastructure patterns so a credential embedded in a URL has
    already been replaced with its server name."""
    for secret in secrets:
        text = re.sub(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", REDACTED, text)
    return text


def classify_infrastructure(text: str, directory, context: str | None = None,
                            secrets=(), safe=frozenset()) -> str:
    """Server-aware replacement of infrastructure references in ``text``.

    Each reference (URL, IPv4/IPv6 with or without port, hostname, FQDN,
    host:port, the aiohttp connect-failure tuple, explicit port references,
    absolute filesystem paths, authorization headers and credential values)
    is replaced with the safe display name of the configured worker it
    belongs to — resolution priority per :class:`ServerDirectory` — or with
    :data:`REDACTED` when the identity cannot be reliably established.
    Applied to diagnostic strings only — never to inference content.
    ``directory=None`` falls back to the plain fixed mask. ``safe`` strings
    pass through untouched (the reviewed worker-settings field vocabulary:
    ``sampling.temperature`` is a setting name, not a hostname)."""
    if directory is None:
        return mask_infrastructure(text, safe)
    if not text or text.strip() in safe:
        return text

    def resolve(host: str, port: int | None) -> str:
        if port is None:
            return directory.label_for_host(host, context) or REDACTED
        return directory.label_for_host_port(host, port, context) or REDACTED

    def repl_url(match):
        url = match.group(0)
        suffix = ""
        while url and url[-1] in ".,;:!?":
            suffix = url[-1] + suffix
            url = url[:-1]
        return (directory.label_for_url(url, context) or REDACTED) + suffix

    def repl_port(match):
        return match.group(1) + \
            (directory.label_for_port(int(match.group(2)), context) or REDACTED)

    def repl_tuple(match):
        inner = match.group(0)[1:-1]
        host_s, _, port_s = inner.partition(",")
        host = host_s.strip().strip("'\"").lower()
        port_s = port_s.strip()
        port = int(port_s) if port_s.isdigit() else None
        return resolve(host, port)

    # Order matters: the quoted tuple form is resolved FIRST (any other rule
    # would consume the inner host before the tuple rule sees it), and whole
    # filesystem paths are consumed BEFORE the hostname rules (a path's
    # segments must not be partially consumed, e.g. ".../server.log").
    text = _HOST_PORT_TUPLE.sub(repl_tuple, text)
    text = _URL.sub(repl_url, text)
    text = _WINDOWS_PATH.sub(REDACTED, text)
    text = _POSIX_PATH.sub(REDACTED, text)
    text = _IPV4.sub(lambda m: resolve(*split_host_port(m.group(0))), text)
    text = _IPV6_BRACKETED.sub(lambda m: resolve(*split_host_port(m.group(0))),
                               text)
    text = _IPV6_BARE.sub(lambda m: resolve(*split_host_port(m.group(0))), text)
    text = _HOST_PORT.sub(lambda m: resolve(*split_host_port(m.group(0))), text)
    text = _HOST_NAME.sub(
        lambda m: directory.label_for_host(m.group(0).lower(), context)
        or REDACTED, text)
    text = _PORT_ASSIGN.sub(repl_port, text)
    text = _AUTH_HEADER.sub(REDACTED, text)
    text = _BEARER_TOKEN.sub(REDACTED, text)
    text = _BASIC_TOKEN.sub(REDACTED, text)
    if secrets:
        text = _replace_secrets(text, secrets)
    return text


def classify_infrastructure_obj(obj, directory, context: str | None = None,
                                secrets=(), safe=frozenset()):
    """Recursively server-aware replacement over a JSON-like structure
    (strings inside dicts and lists). Returns a new structure; the input is
    never mutated. Numbers, booleans and null pass through unchanged."""
    if directory is None:
        return mask_infrastructure_obj(obj, safe)
    if isinstance(obj, str):
        return classify_infrastructure(obj, directory, context, secrets, safe)
    if isinstance(obj, dict):
        return {k: classify_infrastructure_obj(v, directory, context, secrets, safe)
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [classify_infrastructure_obj(v, directory, context, secrets, safe)
                for v in obj]
    return obj