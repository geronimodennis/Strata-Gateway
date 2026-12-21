"""Opaque public IDs (P0.6) and readable public model IDs (owner decision,
21 December 2026): deterministic, injective, secret-derived, stable.

Every computed identifier is an opaque HMAC token over a dedicated persistent
local secret (``<config>.id-secret``), independent of the owner key. The
readable model ID ``{model}-{server}-{computed-id}`` composes sanitized
label components around the FULL computed token — readability never replaces
or weakens the computed identity.
"""
import pytest

import gateway.ids as ids
from gateway.ids import (FALLBACK_SECRET, IdError, load_or_create_secret,
                         public_id, readable_model_id, secret_path_for,
                         server_label, worker_revision)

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


# ---------------------------------------------------------------------------
# Readable public model IDs (owner decision, 21 December 2026)
# ---------------------------------------------------------------------------

def test_normalize_id_component_rules():
    n = ids.normalize_id_component
    # Lowercase; spaces and underscores become hyphens.
    assert n("Qwen4 IQ3-XXS", 64) == "qwen4-iq3-xxs"
    assert n("  Lab_ Qwen  ", 64) == "lab-qwen"
    # Repeated and edge hyphens collapse/trim.
    assert n("A__B--C", 64) == "a-b-c"
    assert n("--a--", 64) == "a"
    # Unsafe characters are dropped; the result stays pure ASCII.
    assert n("model:v2.1 (final)!", 64) == "modelv21-final"
    assert n("Qwen4 IQ3-XXS 262K \u2713", 64) == "qwen4-iq3-xxs-262k"
    assert n("M\u00f6del \u00dcnicode", 64) == "mdel-nicode"
    assert all(ord(c) < 128 for c in n("caf\u00e9 na\u00efve 42", 64))
    # An all-unsafe component normalizes to the empty string.
    assert n("///!!!", 64) == ""
    assert n("", 64) == ""
    # Bounded: truncation never leaves a trailing hyphen.
    long = n("x-" * 100, 64)
    assert len(long) <= 64 and not long.endswith("-")
    # Deterministic: the same input always yields the same output.
    assert n("Stable Name", 64) == n("Stable Name", 64)
    assert n("Stable Name", 64) != n("Other Name", 64)


def test_readable_model_id_composition_and_stability():
    rid = readable_model_id(b"secret", "srv", "model-x", "My Model", "My Server")
    # {model}-{server}-{computed-id}: the FULL token, m_ prefix stripped.
    token = public_id(b"secret", "srv", "model-x")[len("m_"):]
    assert rid == "my-model-my-server-" + token
    assert rid.endswith(token) and not rid.startswith("m_")
    # URL-safe: only [a-z0-9-].
    assert set(rid) <= set("abcdefghijklmnopqrstuvwxyz0123456789-")
    # Deterministic: same inputs -> same ID (stable across restarts).
    assert rid == readable_model_id(b"secret", "srv", "model-x",
                                    "My Model", "My Server")
    # Secret-dependent like the opaque ID (the secret file is the input).
    assert rid != readable_model_id(b"other", "srv", "model-x",
                                    "My Model", "My Server")
    # Same model on a different server -> different ID (server component and
    # server-qualified token both change).
    assert rid != readable_model_id(b"secret", "srv2", "model-x",
                                    "My Model", "My Server")
    # Different model on the same server -> different ID.
    assert rid != readable_model_id(b"secret", "srv", "model-y",
                                    "My Model", "My Server")


def test_readable_model_id_fallbacks_and_bounds():
    token = public_id(b"secret", "srv", "m")[len("m_"):]
    # No readable components at all: the bare token — still unique, URL-safe.
    assert readable_model_id(b"secret", "srv", "m", None, None) == token
    assert readable_model_id(b"secret", "srv", "m", "", "") == token
    # All-unsafe labels are omitted, never published as empty parts.
    assert readable_model_id(b"secret", "srv", "m", "///", "!!!") == token
    # One component only.
    assert readable_model_id(b"secret", "srv", "m", "Model", None) == "model-" + token
    assert readable_model_id(b"secret", "srv", "m", None, "Srv") == "srv-" + token
    # Components are bounded; the computed suffix is NEVER truncated.
    long = readable_model_id(b"secret", "srv", "m", "m" * 200, "s" * 100)
    assert long.endswith("-" + token)
    parts = long[: -len(token)].rstrip("-").split("-")
    assert len(parts) == 2
    assert len(parts[0]) <= ids._MAX_MODEL_COMPONENT
    assert len(parts[1]) <= ids._MAX_SERVER_COMPONENT


def test_readable_ids_do_not_leak_internal_strings():
    """The ID reveals only the approved public label components plus the
    token: no raw backend id, no address, no path, no credential."""
    rid = readable_model_id(b"secret", "private-host-01",
                            "/srv/models/qwen.gguf", "Qwen4", "Strata-mf")
    assert "private-host-01" not in rid
    assert "qwen.gguf" not in rid and "/srv" not in rid
    assert "://" not in rid
    # An infrastructure-bearing server name never reaches the ID as a name:
    # the caller passes the safe display label (the opaque worker label),
    # which normalizes to an opaque-shaped component.
    rid2 = readable_model_id(b"secret", "10.0.0.5:8081", "m", "Qwen4",
                             server_label(b"secret", "10.0.0.5:8081"))
    assert "10.0.0.5" not in rid2 and "8081" not in rid2