"""Database path selection without touching the real installation or home."""

import runpy
import shutil
from pathlib import Path

import pytest

from agent.db import database


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("ZERRA_DB_PATH", raising=False)
    return home


def isolated_install(tmp_path, name):
    """Load the real module from a fake site-packages directory."""
    package = tmp_path / name / "site-packages" / "agent"
    module = package / "db" / "database.py"
    module.parent.mkdir(parents=True)
    shutil.copyfile(database.__file__, module)
    return package, module


def test_new_install_keeps_history_in_home(fake_home, tmp_path):
    package, source = isolated_install(tmp_path, "install-one")
    expected = fake_home / ".zerra" / "zerra.db"
    module = runpy.run_path(str(source))
    assert not expected.parent.exists(), "import should not create files"

    first = module["get_db"]()
    assert Path(first.db_path) == expected
    first.save_repo({"id": "saved", "url": "local-fixture"})
    assert expected.is_file()
    assert not (package / "zerra.db").exists()

    # A new installation should open the same history, not a new empty database.
    second_package, second_source = isolated_install(tmp_path, "install-two")
    second = runpy.run_path(str(second_source))["get_db"]()
    assert second.get_repo("saved")["url"] == "local-fixture"
    assert not (second_package / "zerra.db").exists()


def test_existing_legacy_database_takes_precedence(fake_home, tmp_path):
    package, source = isolated_install(tmp_path, "legacy")
    legacy = package / "zerra.db"
    home_db = fake_home / ".zerra" / "zerra.db"
    home_db.parent.mkdir()
    database.ZerraDatabase(str(legacy)).save_repo({"id": "old", "url": "legacy-fixture"})
    database.ZerraDatabase(str(home_db)).save_repo({"id": "other", "url": "home-fixture"})

    db = runpy.run_path(str(source))["get_db"]()
    assert Path(db.db_path) == legacy
    assert db.get_repo("old")["url"] == "legacy-fixture"
    assert db.get_repo("other") is None
    assert database.ZerraDatabase(str(home_db)).get_repo("other")["url"] == "home-fixture"


def test_configured_path_overrides_legacy_without_creating_home(fake_home, tmp_path, monkeypatch):
    package, source = isolated_install(tmp_path, "configured")
    legacy = package / "zerra.db"
    database.ZerraDatabase(str(legacy)).save_repo({"id": "old", "url": "legacy-fixture"})
    volume = tmp_path / "data"
    volume.mkdir()
    configured = volume / "zerra.db"
    monkeypatch.setenv("ZERRA_DB_PATH", str(configured))

    db = runpy.run_path(str(source))["get_db"]()
    assert Path(db.db_path) == configured
    db.save_repo({"id": "data", "url": "volume-fixture"})
    assert configured.is_file()
    assert db.get_repo("old") is None
    assert not (fake_home / ".zerra").exists()
    assert database.ZerraDatabase(str(legacy)).get_repo("old")["url"] == "legacy-fixture"


def test_explicit_constructor_path_does_not_create_default(fake_home, tmp_path):
    package, source = isolated_install(tmp_path, "explicit")
    explicit = tmp_path / "explicit.db"
    db = runpy.run_path(str(source))["ZerraDatabase"](str(explicit))
    assert Path(db.db_path) == explicit
    assert explicit.is_file()
    assert not (package / "zerra.db").exists()
    assert not (fake_home / ".zerra").exists()


def test_home_vault_directory_is_reused(fake_home, tmp_path):
    _, source = isolated_install(tmp_path, "vault")
    vault = fake_home / ".zerra" / "vault.enc"
    vault.parent.mkdir()
    vault.write_bytes(b"synthetic vault fixture")

    db = runpy.run_path(str(source))["get_db"]()
    assert Path(db.db_path) == vault.parent / "zerra.db"
    assert vault.read_bytes() == b"synthetic vault fixture"
