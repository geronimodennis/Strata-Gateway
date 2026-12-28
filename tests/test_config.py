"""gateway.json validation: every rejection rule from the plan."""
import json

import pytest

from gateway.config import ConfigError, example_config, load_config, validate_config

ENV = {"STRATA_REMOTE_KEY": "remote-secret"}


def test_example_config_is_valid():
    cfg = validate_config(example_config(), env=ENV)
    assert cfg.api_key == "owner-secret"
    assert cfg.listen == "127.0.0.1" and cfg.port == 8080
    # P1.7: the sample is single-port — no public port is injected.
    assert cfg.public_read_only_port is None
    assert [s.name for s in cfg.servers] == ["local", "remote"]
    assert cfg.servers[1].api_key == "remote-secret"
    assert cfg.servers[0].api_key is None


def test_missing_or_empty_api_key_rejected():
    for value in ("", "   ", None):
        data = example_config()
        if value is None:
            del data["api_key"]
        else:
            data["api_key"] = value
        with pytest.raises(ConfigError, match="api_key"):
            validate_config(data, env=ENV)


def test_page_title_optional_and_stripped():
    """pageTitle is optional (owner directive 20 December 2026): omitted ->
    DEFAULT_PAGE_TITLE; a custom value is stored stripped."""
    from gateway.config import DEFAULT_PAGE_TITLE

    data = example_config()
    assert data["pageTitle"] == DEFAULT_PAGE_TITLE   # the sample carries the default
    del data["pageTitle"]                            # omitted -> the default
    assert validate_config(data, env=ENV).page_title == DEFAULT_PAGE_TITLE
    assert DEFAULT_PAGE_TITLE == "Strata Gateway"

    data["pageTitle"] = "  My Lab Gateway  "
    assert validate_config(data, env=ENV).page_title == "My Lab Gateway"


@pytest.mark.parametrize("value", ["", "   ", 42, None, True, ["x"]])
def test_bad_page_title_rejected(value):
    data = example_config()
    data["pageTitle"] = value
    with pytest.raises(ConfigError, match="pageTitle"):
        validate_config(data, env=ENV)


def test_duplicate_key_fields_rejected(tmp_path):
    text = json.dumps(example_config())
    text = text.replace('"api_key": "owner-secret"',
                        '"api_key": "owner-secret", "api_key": "second"')
    path = tmp_path / "gateway.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="duplicate key"):
        load_config(str(path))


@pytest.mark.parametrize("origin", [
    "ftp://worker", "http://worker?x=1", "http://worker#f",
    "http://user:pass@worker", "http://", "", 8080, None,
])
def test_bad_origins(origin):
    data = example_config()
    data["servers"] = [{"name": "s", "origin": origin}]
    with pytest.raises(ConfigError):
        validate_config(data, env=ENV)


def test_origin_path_prefix_supported():
    """Reverse-proxy / Tailscale Serve path prefixes are preserved and a
    trailing slash is normalized away (P2.4)."""
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "https://worker.example.ts.net/strata/"}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].origin == "https://worker.example.ts.net/strata"
    data["servers"] = [{"name": "s", "origin": "http://worker/path"}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].origin == "http://worker/path"


def test_empty_backend_key_means_anonymous():
    """An empty inline backend key is anonymous access; only the owner key
    stays mandatory (P2.4)."""
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1", "api_key": ""}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].api_key is None
    data["servers"] = [{"name": "s", "origin": "http://a:1", "api_key": "   "}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].api_key is None
    data["servers"] = [{"name": "s", "origin": "http://a:1", "api_key": 5}]
    with pytest.raises(ConfigError):
        validate_config(data, env=ENV)


def test_origin_port_defaults_and_normalization():
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "https://Worker.EXAMPLE.TS.NET/"}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].origin == "https://worker.example.ts.net"
    data["servers"] = [{"name": "s", "origin": "http://worker.example.ts.net:443"}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].origin == "http://worker.example.ts.net:443"


def test_self_routing_loop_rejected():
    for origin in ("http://127.0.0.1:8080", "http://localhost:8080"):
        data = example_config()
        data["servers"] = [{"name": "s", "origin": origin}]
        with pytest.raises(ConfigError, match="self-routing"):
            validate_config(data, env=ENV)
    # Legacy dual mode: the explicit public listener also self-routes.
    data = example_config()
    data["public_read_only_port"] = 8085
    data["servers"] = [{"name": "s", "origin": "http://127.0.0.1:8085"}]
    with pytest.raises(ConfigError, match="self-routing"):
        validate_config(data, env=ENV)


def test_single_port_default_and_explicit_dual_opt_in():
    """P1.7: omitted ``public_read_only_port`` selects single-port mode
    (None) — validation never injects the old implicit 8085. An explicit
    value opts in to the legacy dual listeners; an explicit null is rejected,
    not treated as omitted."""
    data = example_config()
    assert "public_read_only_port" not in data      # the sample omits it
    cfg = validate_config(data, env=ENV)
    assert cfg.public_read_only_port is None        # omitted -> single-port
    data["public_read_only_port"] = 8085            # explicit -> legacy dual
    cfg = validate_config(data, env=ENV)
    assert cfg.public_read_only_port == 8085
    data["public_read_only_port"] = None            # explicit null rejected
    with pytest.raises(ConfigError, match="public_read_only_port"):
        validate_config(data, env=ENV)
    data["public_read_only_port"] = True            # boolean rejected
    with pytest.raises(ConfigError, match="public_read_only_port"):
        validate_config(data, env=ENV)


def test_duplicate_server_names_rejected():
    data = example_config()
    data["servers"] = [{"name": "same", "origin": "http://a:1"},
                       {"name": "same", "origin": "http://b:2"}]
    with pytest.raises(ConfigError, match="duplicate"):
        validate_config(data, env=ENV)


@pytest.mark.parametrize("name", ["", " lead", "trail ", "a--b c", "-leading", "ok"])
def test_server_name_rules(name):
    data = example_config()
    data["servers"] = [{"name": name, "origin": "http://a:1"}]
    if name == "ok":
        validate_config(data, env=ENV)
    else:
        with pytest.raises(ConfigError):
            validate_config(data, env=ENV)


def test_env_secret_missing_or_conflicting():
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1", "api_key_env": "NOT_SET"}]
    with pytest.raises(ConfigError, match="NOT_SET"):
        validate_config(data, env=ENV)
    data["servers"] = [{"name": "s", "origin": "http://a:1",
                        "api_key": "inline", "api_key_env": "STRATA_REMOTE_KEY"}]
    with pytest.raises(ConfigError, match="not both"):
        validate_config(data, env=ENV)


def test_unknown_keys_rejected():
    data = example_config()
    data["bogus"] = 1
    with pytest.raises(ConfigError, match="bogus"):
        validate_config(data, env=ENV)
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1", "extra": True}]
    with pytest.raises(ConfigError, match="extra"):
        validate_config(data, env=ENV)


@pytest.mark.parametrize("overrides", [
    {"port": 0}, {"port": 70000}, {"port": "8080"}, {"port": True},
    {"public_read_only_port": 8080},
    {"metrics_interval_seconds": 0}, {"discovery_interval_seconds": -1},
    {"discovery_healthy_interval_seconds": 0},
    {"discovery_max_interval_seconds": -1},
    {"probe_timeout_seconds": 0}, {"history_seconds": 0},
    {"max_public_streams": 1.5}, {"public_requests_per_minute_per_ip": 0},
])
def test_bad_numbers_and_ports(overrides):
    data = example_config()
    data.update(overrides)
    with pytest.raises(ConfigError):
        validate_config(data, env=ENV)


def test_adaptive_discovery_bounds():
    """DESIGN section 3 config: the base interval is the per-server
    minimum/first-backoff delay, the healthy cadence defaults to three
    times the base when omitted (None), the maximum caps backoff and
    recovery probes — and a maximum below the base fails closed."""
    # Omitted keys -> defaults: base 10 s, healthy auto (None), max 300 s.
    cfg = validate_config({"api_key": "k", "servers": []}, env=ENV)
    assert cfg.discovery_interval_seconds == 10.0
    assert cfg.discovery_healthy_interval_seconds is None
    assert cfg.discovery_max_interval_seconds == 300.0

    # The shipped example pins an explicit healthy cadence.
    cfg = validate_config(example_config(), env=ENV)
    assert cfg.discovery_healthy_interval_seconds == 30.0
    assert cfg.discovery_max_interval_seconds == 300.0

    # A maximum below the base is contradictory — named, never silent.
    data = example_config()
    data["discovery_max_interval_seconds"] = 5
    with pytest.raises(ConfigError,
                       match="discovery_max_interval_seconds.*"
                             "discovery_interval_seconds"):
        validate_config(data, env=ENV)


def test_stream_limit_canonical_key_and_zero_default():
    """Owner decision (25 December 2026): the canonical config name is
    ``max_streams_per_client_per_server``. Omitted -> 0: unlimited at the
    gateway, Strata Serve owns admission."""
    cfg = validate_config(example_config(), env=ENV)
    assert cfg.max_streams_per_client_per_server == 0
    data = example_config()
    data["max_streams_per_client_per_server"] = 3
    cfg = validate_config(data, env=ENV)
    assert cfg.max_streams_per_client_per_server == 3


def test_stream_limit_legacy_alias_accepted():
    """The legacy ``max_streams_per_ip`` is accepted as an alias when the
    canonical key is absent (backward compatibility for existing configs)."""
    data = example_config()
    del data["max_streams_per_client_per_server"]
    data["max_streams_per_ip"] = 5
    cfg = validate_config(data, env=ENV)
    assert cfg.max_streams_per_client_per_server == 5


def test_stream_limit_both_keys_rejected():
    """Specifying the canonical key AND the legacy alias is a clear error."""
    data = example_config()                    # canonical key present (0)
    data["max_streams_per_ip"] = 1
    with pytest.raises(ConfigError, match="cannot both be set"):
        validate_config(data, env=ENV)


def test_stream_limit_bad_values_rejected():
    for value in (-1, 1.5, True, "3"):
        data = example_config()
        data["max_streams_per_client_per_server"] = value
        with pytest.raises(ConfigError,
                           match="max_streams_per_client_per_server"):
            validate_config(data, env=ENV)


def test_expected_model_rules():
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1", "expected_model": "  m  "}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].expected_model == "m"
    data["servers"] = [{"name": "s", "origin": "http://a:1", "expected_model": ""}]
    with pytest.raises(ConfigError):
        validate_config(data, env=ENV)


def test_models_entries_validate():
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1", "models": [
        {"id": "m1", "alias": "fast", "enabled": True, "monitor": True},
        {"id": "m2", "enabled": False},
    ]}]
    cfg = validate_config(data, env=ENV)
    models = cfg.servers[0].models
    assert models[0].id == "m1" and models[0].alias == "fast"
    assert models[0].enabled and models[0].monitor
    assert models[1].id == "m2" and not models[1].enabled
    assert cfg.servers[0].monitored          # one enabled+monitored entry
    data["servers"] = [{"name": "s", "origin": "http://a:1", "models": [
        {"id": "m1", "monitor": False}, {"id": "m2", "monitor": False, "enabled": False},
    ]}]
    cfg = validate_config(data, env=ENV)
    assert not cfg.servers[0].monitored      # every enabled entry opts out


def test_display_name_validation_and_duplicates():
    """P1.13: ``display_name`` is the explicitly approved human-readable
    public label. Non-empty string only, stored stripped; duplicates across
    servers are allowed (it is a display value, not a routing key). Safety
    (an infrastructure-bearing label never becomes a public label) is
    resolved by the registry at publication, never rejected here."""
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1", "models": [
        {"id": "m1", "display_name": "  Lab Qwen4  "},
    ]}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].models[0].display_name == "Lab Qwen4"   # stripped
    # Duplicates across servers are allowed.
    data["servers"] = [
        {"name": "a", "origin": "http://a:1", "models": [{"id": "m", "display_name": "Same"}]},
        {"name": "b", "origin": "http://b:2", "models": [{"id": "n", "display_name": "Same"}]},
    ]
    cfg = validate_config(data, env=ENV)
    assert [m.display_name for m in cfg.servers[0].models] == ["Same"]
    assert [m.display_name for m in cfg.servers[1].models] == ["Same"]
    # An address-bearing label is accepted here (safety is a publication
    # concern), but an empty or wrongly typed value is rejected.
    data["servers"] = [{"name": "s", "origin": "http://a:1", "models": [
        {"id": "m", "display_name": "10.0.0.5:8081"},
    ]}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].models[0].display_name == "10.0.0.5:8081"
    for bad in ("", "   ", 5, True, ["x"], {"a": 1}):
        data["servers"] = [{"name": "s", "origin": "http://a:1",
                            "models": [{"id": "m", "display_name": bad}]}]
        with pytest.raises(ConfigError):
            validate_config(data, env=ENV)


def test_models_defaults_and_no_entries():
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1"}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].models is None     # backward compatible
    assert cfg.servers[0].monitored
    data["servers"] = [{"name": "s", "origin": "http://a:1", "models": [
        {"id": "m1"}, {"id": " m2 "},
    ]}]
    cfg = validate_config(data, env=ENV)
    assert [m.id for m in cfg.servers[0].models] == ["m1", "m2"]
    assert all(m.enabled and m.monitor for m in cfg.servers[0].models)


@pytest.mark.parametrize("models", [
    [{"id": ""}],                            # empty id
    [{"id": "m", "enabled": "yes"}],         # non-bool enabled
    [{"id": "m", "monitor": 1}],             # non-bool monitor
    [{"id": "m", "bogus": 1}],               # unknown key
    "not-a-list",                            # wrong type
    [{"id": "m"}, {"id": "m"}],              # duplicate id on one server
    [{"id": "m", "alias": "has space"}],     # alias rules
    [{"id": "m", "alias": "-lead"}],
])
def test_bad_model_entries(models):
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1", "models": models}]
    with pytest.raises(ConfigError):
        validate_config(data, env=ENV)


def test_alias_unique_across_servers():
    data = example_config()
    data["servers"] = [
        {"name": "a", "origin": "http://a:1", "models": [{"id": "m", "alias": "fast"}]},
        {"name": "b", "origin": "http://b:2", "models": [{"id": "n", "alias": "fast"}]},
    ]
    with pytest.raises(ConfigError, match="alias"):
        validate_config(data, env=ENV)


def test_load_config_file_errors(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(str(tmp_path / "missing.json"))
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(str(path))


def test_load_config_accepts_windows_byte_order_marks(tmp_path):
    """Windows editors prepend byte-order marks: PowerShell 5.1's
    Set-Content -Encoding utf8 writes a UTF-8 BOM and Out-File defaults to
    UTF-16. load_config must accept both, and plain UTF-8 must keep working.
    """
    data = example_config()
    text = json.dumps(data)

    plain = tmp_path / "plain.json"
    plain.write_text(text, encoding="utf-8")
    assert load_config(str(plain), env=ENV).api_key == data["api_key"]

    bom = tmp_path / "bom.json"
    bom.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    assert load_config(str(bom), env=ENV).api_key == data["api_key"]

    utf16 = tmp_path / "utf16.json"
    utf16.write_bytes(text.encode("utf-16"))          # UTF-16 LE with BOM
    assert load_config(str(utf16), env=ENV).api_key == data["api_key"]


def test_servers_may_be_empty():
    data = example_config()
    data["servers"] = []
    cfg = validate_config(data, env=ENV)
    assert cfg.servers == ()


def test_example_file_matches_example_config():
    """gateway.json.example must stay in sync with example_config()."""
    from pathlib import Path

    example_path = Path(__file__).resolve().parent.parent / "gateway.json.example"
    on_disk = json.loads(example_path.read_text(encoding="utf-8"))
    canonical = example_config()
    assert on_disk == canonical
    cfg = validate_config(on_disk, env=ENV)
    assert [s.name for s in cfg.servers] == ["local", "remote"]
