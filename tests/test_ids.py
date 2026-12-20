"""Opaque public IDs (P0.6): deterministic, injective, secret-derived, stable.

The legacy readable ``server--model`` scheme is retired: host labels and model
paths survived percent-encoding, so every public identifier is now an opaque
HMAC token over a dedicated persistent local secret (``<config>.id-secret``),
independent of the owner key.
"""
import pytest

import gateway.ids as ids
from gateway.ids import (FALLBACK_SECRET, IdError, load_or_create_secret,
                         public_id, secret_path_for, server_label,
                         worker_revision)

ALPHABET = set("abcdefghijklmnopqrstuvwxyz234567")   # lower base32, no padding


def test_ids_are_opaque_tokens():
    pid = public_id(b"secret", "myserver", "my-model")
    assert pid.startswith("m_") and len(pid) == 18
    label = server_label(b"secret", "myserver")
    assert label.startswith("s_") and len(label) == 18
    # The token alphabet carries no structure: no hyphens, slashes or percents.
    assert set(pid[2:]) <= ALPHABET
    assert set(label[2:]) <= ALPHABET


def test_deterministic_and_secret_dependent():
    # Same secret + same pair -> same ID: stable across restarts.
    assert public_id(b"secret", "s", "m") == public_id(b"secret", "s", "m")
    assert server_label(b"secret", "s") == server_label(b"secret", "s")
    # A different secret yields different IDs (the secret file is the input).
    assert public_id(b"secret", "s", "m") != public_id(b"other", "s", "m")


def test_worker_revision_opaque_stable_and_identity_bound():
    """P1.5 privacy: the worker-revision token identifies the worker behind a
    name without revealing its URL, IP, port or credentials. Stable across
    refreshes/restarts while the config is unchanged; a replacement (different
    origin or credentials) yields a different token."""
    rev = worker_revision(b"secret", "srv", "http://10.0.0.5:8081", "key1")
    assert rev.startswith("w_") and len(rev) == 18
    assert set(rev[2:]) <= ALPHABET
    # Stable: same inputs -> same token (refreshes and restarts).
    assert rev == worker_revision(b"secret", "srv", "http://10.0.0.5:8081",
                                  "key1")
    # Opaque: no URL, host, port or credential survives in the token.
    for leak in ("http", "10.0.0.5", "8081", "key1", "srv"):
        assert leak not in rev
    # A replacement worker (same name, different origin) changes the token.
    assert rev != worker_revision(b"secret", "srv", "http://10.0.0.6:8081",
                                  "key1")
    # A credential replacement changes the token.
    assert rev != worker_revision(b"secret", "srv", "http://10.0.0.5:8081",
                                  "key2")
    assert rev != worker_revision(b"secret", "srv", "http://10.0.0.5:8081",
                                  None, "KEY_ENV")
    # None/empty credential inputs are tolerated (open-auth workers).
    assert worker_revision(b"secret", "srv", "http://h:1", None) == \
        worker_revision(b"secret", "srv", "http://h:1", "")
    # A different secret changes the token (secret-file dependency).
    assert rev != worker_revision(b"other", "srv", "http://10.0.0.5:8081",
                                  "key1")
    with pytest.raises(IdError):
        worker_revision(b"secret", "", "http://h:1")


def test_injective_across_pairs_and_servers():
    pairs = [("a", "b"), ("b", "a"), ("a-b", "c"), ("a", "b-c"),
             ("workstation-mf", "models/qwen.gguf"),
             ("workstation-mf", "models/ally.gguf"),
             ("workstation-mf ", "models/qwen.gguf")]
    tokens = [public_id(b"s", n, m) for n, m in pairs]
    assert len(set(tokens)) == len(tokens)          # distinct pairs, distinct IDs
    names = ["a", "b", "a-b", "workstation-mf"]
    labels = [server_label(b"s", n) for n in names]
    assert len(set(labels)) == len(names)           # distinct names, distinct labels


def test_internal_strings_do_not_survive():
    pid = public_id(b"s", "private-host-01", "/srv/models/qwen.gguf")
    assert "private-host-01" not in pid
    assert "/srv/models/qwen.gguf" not in pid
    assert set(pid[2:]) <= ALPHABET                 # nothing readable survives
    # Domain separation: server and model tokens use different domains, so a
    # server label never equals a model ID even for the same string.
    assert server_label(b"s", "dup") != public_id(b"s", "dup", "dup")


def test_empty_inputs_rejected():
    for server, model in [("", "m"), ("s", "")]:
        try:
            public_id(b"s", server, model)
        except IdError:
            continue
        raise AssertionError(f"({server!r}, {model!r}) should raise IdError")
    try:
        server_label(b"s", "")
    except IdError:
        return
    raise AssertionError("empty server name should raise IdError")


def test_load_or_create_secret_is_stable_and_independent_of_the_key(tmp_path):
    cfg = tmp_path / "gateway.json"
    assert secret_path_for(str(cfg)) == str(cfg) + ".id-secret"

    secret = load_or_create_secret(str(cfg))         # first use: created
    assert len(secret) == 32
    assert load_or_create_secret(str(cfg)) == secret  # restart: stable

    # Independent of the owner key: rotating api_key never changes an ID.
    cfg.write_text('{"api_key": "rotated"}', encoding="utf-8")
    assert load_or_create_secret(str(cfg)) == secret

    # A corrupt file is regenerated, never silently reused, and stabilizes.
    path = secret_path_for(str(cfg))
    with open(path, "w", encoding="ascii") as fh:
        fh.write("zzz-not-hex")
    fresh = load_or_create_secret(str(cfg))
    assert fresh != secret and len(fresh) == 32
    assert load_or_create_secret(str(cfg)) == fresh


def test_fallback_secret_is_deterministic():
    assert FALLBACK_SECRET
    assert public_id(FALLBACK_SECRET, "s", "m") == public_id(FALLBACK_SECRET, "s", "m")