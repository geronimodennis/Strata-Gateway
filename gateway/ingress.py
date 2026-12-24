"""Ingress trust: who may speak of forwarding (P0.4/P1.7 centralization).

A peer is a trusted ingress only when it IS the loopback socket peer: a
TLS-terminating Serve/Funnel-style ingress or a same-machine reverse proxy
dials the listener locally and sets the forwarding headers. Every other peer
is direct — its ``X-Forwarded-*`` chain is self-asserted and must not decide
security, bucketing, origin validation, credential transport or URL
rewriting. The gateway terminates no TLS itself, so a direct peer's socket
is the only transport evidence there is.

Shared so the app (auth, rate limiting, unlock) and the proxy (image-file
URL rewriting, P1.18) apply exactly the same trust rule.

Network-agnostic credential transport (owner directive, 20 December 2026,
trust-the-network): the gateway accepts the protocol that actually arrives —
HTTP over a plain-HTTP transport, HTTPS over a TLS-protected one — and does
NOT gate credentials on transport. Protecting the wire (WireGuard, LAN,
TLS, a tunnel, ...) is the deployment's responsibility, not a gateway
precondition, so neither a provider-specific address range nor a transport
requirement decides credential admission. :func:`request_is_secure` still
reports the actual transport and drives the protocol-mirroring details —
the session cookie's ``Secure`` flag and the proxy's image-file URL scheme —
but never refuses a request. Whether the path is localhost, LAN, WAN, a VPN
overlay (Tailscale, WireGuard, ...) or a reverse proxy is the deployment's
business, not the gateway's: an IP range is not evidence of encryption or
of authenticated network membership, so no provider-specific range is
trusted here either.
"""
from __future__ import annotations

LOOPBACK_PEERS = frozenset(("127.0.0.1", "::1", "localhost"))


def is_loopback_peer(peer: str) -> bool:
    """True for loopback socket peers, including IPv4-mapped IPv6 forms
    (``::ffff:127.0.0.1``)."""
    peer = (peer or "").lower()
    if peer.startswith("::ffff:"):
        peer = peer[len("::ffff:"):]
    return peer in LOOPBACK_PEERS


def trusted_ingress(peer: str) -> bool:
    """True when the socket peer is a trusted local ingress (loopback)."""
    return is_loopback_peer(peer)


def client_identity(peer: str, forwarded_for: str | None) -> str:
    """Per-client identity for bucketing (P0.4/P1.7 centralization, security
    review 24 December 2026): ONE identity rule shared by the public rate
    limiter and the proxy's stream slots.

    A trusted (loopback) ingress dials the listener locally and sets
    ``X-Forwarded-For`` to the real visitor, so its FIRST entry selects the
    bucket and distinguishes visitors. A direct remote client cannot move
    its bucket by sending forwarding headers: its untrusted chain is ignored
    and the socket peer decides. A trusted ingress with no usable chain falls
    back to its peer, exactly like the rate limiter always did.
    """
    peer = (peer or "").strip() or "unknown"
    if not trusted_ingress(peer):
        return peer
    if forwarded_for:
        first = forwarded_for.split(",")[0].strip()
        if first:
            return first
    return peer


def request_is_secure(request) -> bool:
    """True when the request's transport is HTTPS — directly or behind a TLS
    terminating ingress, with explicit peer verification (P0.4/P1.7).

    The forwarded protocol counts only from a trusted (loopback) ingress —
    a TLS-terminating proxy or a same-machine reverse proxy. A direct peer's
    self-asserted ``X-Forwarded-Proto`` is ignored: the gateway terminates no
    TLS itself, so a direct peer's socket is the only transport evidence and
    a remote direct peer over plain HTTP is not secure. Provider-independent:
    the answer depends on the socket peer and the actual transport only,
    never on an address range (owner directive 20 December)."""
    if trusted_ingress(request.remote or ""):
        forwarded = request.headers.get("X-Forwarded-Proto", "")
        if forwarded:
            return forwarded.split(",")[0].strip().lower() == "https"
    return request.url.scheme == "https"
