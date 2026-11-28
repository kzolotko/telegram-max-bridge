import os
from unittest.mock import Mock

import pytest
import yaml

from src import admin_bot, setup
from src.admin_bot import AdminBot
from src.config import load_config, migrate_config, read_topology, save_topology


@pytest.fixture
def editors(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "users": [{"name": "one", "telegram_user_id": 11, "max_user_id": 21}],
        "bridges": [{"name": "group", "telegram_chat_id": -42, "max_chat_id": 700, "users": ["one"]}],
        "other": {"preserve": True},
    }))
    path.chmod(0o640)
    monkeypatch.setattr(setup, "CONFIG_FILE", str(path))
    monkeypatch.setattr(admin_bot, "CONFIG_FILE", str(path))
    return path, object.__new__(AdminBot)


def test_concurrent_cli_and_admin_edits_do_not_overwrite(editors):
    path, admin = editors
    users, bridges, cli_copy = setup._load_existing_config()
    admin_copy = admin._read_config_raw()
    admin_copy["bridges"][0]["name"] = "renamed"
    admin._write_config_raw(admin_copy)
    with pytest.raises(ValueError, match="changed during editing"):
        setup.write_config(users, bridges, str(path), cli_copy)
    current = read_topology(path)
    assert current["bridges"][0]["name"] == "renamed"
    assert current["other"] == {"preserve": True}
    assert path.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("editor", ["admin", "cli"])
@pytest.mark.parametrize("invalid", ["account", "route", "unknown"])
def test_editors_share_validation(editors, editor, invalid):
    path, admin = editors
    original = path.read_bytes()
    doc = admin._read_config_raw()
    if invalid == "account":
        doc["users"].append(dict(doc["users"][0], name="two", max_user_id=22))
    elif invalid == "route":
        doc["bridges"].append(dict(doc["bridges"][0], name="other"))
    else:
        doc["bridges"][0]["users"] = ["missing"]
    with pytest.raises(ValueError):
        if editor == "admin":
            admin._write_config_raw(doc)
        else:
            setup.write_config(doc["users"], doc["bridges"], str(path), doc)
    assert path.read_bytes() == original


def test_failed_replace_preserves_original(editors, monkeypatch):
    path, admin = editors
    original = path.read_bytes()
    doc = admin._read_config_raw()
    doc["other"] = "updated"
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("replace failed")))
    with pytest.raises(OSError):
        save_topology(path, doc)
    assert path.read_bytes() == original
    assert {f.name for f in path.parent.iterdir()} == {"config.yaml", "config.yaml.lock"}


def test_legacy_config_uses_shared_parser_and_migrates_without_data_loss(tmp_path):
    path = tmp_path / "config.yaml"
    bridge = dict(name="family", telegram_chat_id=-42, max_chat_id=700)
    data = {"api_id": 1, "api_hash": "example", "option": True, "bridges": [
        dict(bridge, user=dict(name="one", telegram_user_id=11, max_user_id=21)),
        dict(bridge, user=dict(name="two", telegram_user_id=12, max_user_id=22)),
    ]}
    path.write_text(yaml.safe_dump(data))
    original = path.read_bytes()
    before = load_config(str(path), str(tmp_path / "missing.yaml"))
    assert migrate_config(str(path))
    assert not migrate_config(str(path))
    assert path.with_suffix(".yaml.bak").read_bytes() == original
    assert load_config(str(path), str(tmp_path / "missing.yaml")) == before
    assert read_topology(path)["option"] is True
    data["bridges"][1]["user"]["name"] = "one"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="Conflicting legacy account"):
        read_topology(path)
