"""gateway.json validation: every rejection rule from the plan."""
import json

import pytest

from gateway.config import ConfigError, example_config, load_config, validate_config

ENV = {"STRATA_REMOTE_KEY": "remote-secret"}


def test_example_config_is_valid():
    cfg = validate_config(example_config(), env=ENV)
    assert cfg.api_key == "owner-secret"
    assert cfg.listen == "127.0.0.1" and cfg.port == 8080
    assert cfg.public_read_only_port == 8085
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


def test_duplicate_key_fields_rejected(tmp_path):
    text = json.dumps(example_config())
    text = text.replace('"api_key": "owner-secret"',
                        '"api_key": "owner-secret", "api_key": "second"')
    path = tmp_path / "gateway.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="duplicate key"):
        load_config(str(path))


@pytest.mark.parametrize("origin", [
    "ftp://worker", "http://worker/path", "http://worker?x=1", "http://worker#f",
    "http://user:pass@worker", "http://", "", 8080, None,
])
def test_bad_origins(origin):
    data = example_config()
    data["servers"] = [{"name": "s", "origin": origin}]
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
    for origin in ("http://127.0.0.1:8080", "http://localhost:8080",
                   "http://127.0.0.1:8085"):
        data = example_config()
        data["servers"] = [{"name": "s", "origin": origin}]
        with pytest.raises(ConfigError, match="self-routing"):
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
    {"probe_timeout_seconds": 0}, {"history_seconds": 0},
    {"max_public_streams": 1.5}, {"public_requests_per_minute_per_ip": 0},
])
def test_bad_numbers_and_ports(overrides):
    data = example_config()
    data.update(overrides)
    with pytest.raises(ConfigError):
        validate_config(data, env=ENV)


def test_expected_model_rules():
    data = example_config()
    data["servers"] = [{"name": "s", "origin": "http://a:1", "expected_model": "  m  "}]
    cfg = validate_config(data, env=ENV)
    assert cfg.servers[0].expected_model == "m"
    data["servers"] = [{"name": "s", "origin": "http://a:1", "expected_model": ""}]
    with pytest.raises(ConfigError):
        validate_config(data, env=ENV)


def test_load_config_file_errors(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(str(tmp_path / "missing.json"))
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(str(path))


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
