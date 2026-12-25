"""YAML surgical rendering, atomic mode writes, and permission policy checks."""

import base64
import os

import pytest
import yaml

from quickquip.config_sync.bundle import asset_bytes
from quickquip.configuration import files, snapshot
from quickquip.configuration.errors import ConfigError
from quickquip.configuration.inventory import entry
from quickquip.configuration.text import render_yaml


def test_render_yaml_deletes_nested_mapping_without_eating_next_sibling():
    original = b"parent:\n  a: 1\n  b:\n    c: 2\n  d: 3\n"
    value = {"parent": {"a": 1, "d": 3}}
    result = render_yaml(value, original)
    assert yaml.safe_load(result) == value
    assert b"d: 3" in result


def test_render_yaml_deletes_first_key_of_mapping_in_block_sequence():
    original = b"items:\n  - a: 1\n    b: 2\n  - a: 3\n    b: 4\n"
    value = {"items": [{"b": 2}, {"a": 3, "b": 4}]}
    result = render_yaml(value, original)
    assert yaml.safe_load(result) == value


def test_render_yaml_deletes_last_remaining_key_of_mapping():
    original = b"parent:\n  a: 1\n  b:\n    c: 2\n  d: 3\n"
    value = {"parent": {"a": 1, "b": {}, "d": 3}}
    result = render_yaml(value, original)
    assert yaml.safe_load(result) == value


def test_render_yaml_adds_key_to_nested_mapping_without_corrupting_sibling():
    original = b"parent:\n  a: 1\n  b:\n    c: 2\n  d: 3\n"
    value = {"parent": {"a": 1, "b": {"c": 2, "e": 5}, "d": 3}}
    result = render_yaml(value, original)
    assert yaml.safe_load(result) == value


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_files_write_json_and_install_pass_mode_to_durable_write(tmp_path, monkeypatch):
    calls = []
    real_write = files.durable_write

    def spy(path, content, *, mode=None):
        calls.append((path, mode))
        return real_write(path, content, mode=mode)

    monkeypatch.setattr(files, "durable_write", spy)
    meta = tmp_path / "meta.json"
    files.write_json(meta, {"ok": True})
    assert calls[-1] == (meta, 0o600)
    assert (meta.stat().st_mode & 0o777) == 0o600

    target = {"config/admins.toml": entry(b"superusers=[]\n", 0o640)}
    files.install(tmp_path, {}, target)
    assert calls[-1] == (tmp_path / "config/admins.toml", 0o640)
    assert ((tmp_path / "config/admins.toml").stat().st_mode & 0o777) == 0o640


@pytest.mark.parametrize("bad_mode", [0o666, 0o646, 0o602])
def test_world_writable_modes_rejected_in_bundle_and_snapshot(bad_mode):
    encoded = base64.b64encode(b"x = 1\n").decode("ascii")
    with pytest.raises(ConfigError):
        asset_bytes({"content": encoded, "mode": bad_mode}, name="config/admins.toml")
    with pytest.raises(ConfigError):
        snapshot.validate(
            {
                "document": {},
                "scopes": {},
                "text_modes": {},
                "files": {"config/admins.toml": {"content": encoded, "mode": bad_mode}},
            }
        )


@pytest.mark.parametrize("bad_mode", [0o660, 0o700, 0o641, 0o666])
def test_secret_files_reject_write_and_execute_bits(bad_mode):
    encoded = base64.b64encode(b"PORT=5000\n").decode("ascii")
    for secret_name in (".env", "prod/sendkey.env"):
        with pytest.raises(ConfigError):
            asset_bytes({"content": encoded, "mode": bad_mode}, name=secret_name)
        with pytest.raises(ConfigError):
            snapshot.validate(
                {
                    "document": {},
                    "scopes": {},
                    "text_modes": {},
                    "files": {secret_name: {"content": encoded, "mode": bad_mode}},
                }
            )


@pytest.mark.parametrize("ok_mode", [0o600, 0o640, 0o644])
def test_secret_files_allow_standard_read_modes(tmp_path, ok_mode):
    from quickquip.llm.config_service import ConfigService

    service = ConfigService(tmp_path / "config/managed/config.db")
    service.initialize()
    document = service.read()["document"]
    encoded = base64.b64encode(b"PORT=5000\n").decode("ascii")
    assert asset_bytes({"content": encoded, "mode": ok_mode}, name=".env") == b"PORT=5000\n"
    assert (
        asset_bytes({"content": encoded, "mode": ok_mode}, name="prod/sendkey.env")
        == b"PORT=5000\n"
    )
    validated = snapshot.validate(
        {
            "document": document,
            "scopes": {},
            "text_modes": {},
            "files": {
                ".env": {"content": encoded, "mode": ok_mode},
                "prod/sendkey.env": {"content": encoded, "mode": ok_mode},
            },
        }
    )
    assert validated["files"][".env"]["mode"] == ok_mode
    assert validated["files"]["prod/sendkey.env"]["mode"] == ok_mode


@pytest.mark.parametrize("style", ["|", ">"])
def test_render_yaml_replaces_block_scalar_without_eating_next_sibling(style):
    original = f"outer:\n  a: {style}\n    line1\n  b: 2\n".encode("utf-8")
    value = {"outer": {"a": "short", "b": 2}}
    result = render_yaml(value, original)
    assert yaml.safe_load(result) == value
    assert b"b: 2" in result


@pytest.mark.parametrize("replacement", ["short", {"k": 1}, [1, 2]])
def test_render_yaml_replaces_empty_null_scalar_with_separator(replacement):
    original = b"outer:\n  a:\n  b: 2\n"
    value = {"outer": {"a": replacement, "b": 2}}
    result = render_yaml(value, original)
    assert yaml.safe_load(result) == value


def test_render_yaml_replaces_empty_sequence_null_with_separator():
    original = b"items:\n  -\n  - 2\n"
    value = {"items": ["first", 2]}
    result = render_yaml(value, original)
    assert yaml.safe_load(result) == value
