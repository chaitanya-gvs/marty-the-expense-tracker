"""
Tests for the secret box (encryption of stored credentials).
Run from backend/ with: poetry run pytest tests/test_secret_box.py -v
"""
import os
import stat

import pytest
from cryptography.fernet import Fernet

from src.utils import secret_box
from src.utils.secret_box import SecretKeyError, decrypt, encrypt, ensure_key, is_encrypted
from src.utils.settings import get_settings


@pytest.fixture(autouse=True)
def _isolated_key(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    # Empty, not unset, so a key in configs/.env cannot leak into the test.
    monkeypatch.setenv("MARTY_SECRET_KEY", "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_round_trip_is_prefixed_and_hides_plaintext():
    token = encrypt("hunter2")
    assert token.startswith("enc:v1:") and "hunter2" not in token
    assert decrypt(token) == "hunter2"


def test_is_encrypted():
    assert is_encrypted(encrypt("hunter2"))
    assert not is_encrypted("hunter2")


def test_legacy_plaintext_passes_through():
    assert decrypt("hunter2") == "hunter2"


def test_key_file_created_private(tmp_path):
    encrypt("x")
    assert (tmp_path / "master.key").stat().st_mode & 0o777 == 0o600


def test_ensure_key_without_ciphertext_creates_key_once(tmp_path):
    ensure_key(has_ciphertext=False)
    key = (tmp_path / "master.key").read_bytes()
    ensure_key(has_ciphertext=False)
    ensure_key(has_ciphertext=True)
    assert (tmp_path / "master.key").read_bytes() == key


def test_missing_key_with_ciphertext_refuses(tmp_path):
    with pytest.raises(SecretKeyError):
        ensure_key(has_ciphertext=True)
    assert not (tmp_path / "master.key").exists()


def test_decrypt_without_key_raises_and_creates_nothing(tmp_path):
    token = encrypt("hunter2")
    (tmp_path / "master.key").unlink()
    with pytest.raises(SecretKeyError):
        decrypt(token)
    assert not (tmp_path / "master.key").exists()


def test_wrong_key_raises_secret_key_error(tmp_path):
    token = encrypt("hunter2")
    (tmp_path / "master.key").write_bytes(Fernet.generate_key())
    with pytest.raises(SecretKeyError):
        decrypt(token)


def test_env_key_wins_over_key_file(tmp_path, monkeypatch):
    env_key = Fernet.generate_key()
    monkeypatch.setenv("MARTY_SECRET_KEY", env_key.decode())
    get_settings.cache_clear()
    token = encrypt("hunter2")
    assert Fernet(env_key).decrypt(token.removeprefix("enc:v1:").encode()) == b"hunter2"
    assert not (tmp_path / "master.key").exists()


def test_malformed_key_raises_without_echoing_it(monkeypatch):
    monkeypatch.setenv("MARTY_SECRET_KEY", "not-a-real-key")
    get_settings.cache_clear()
    with pytest.raises(SecretKeyError) as excinfo:
        ensure_key(has_ciphertext=False)
    assert "not-a-real-key" not in str(excinfo.value)


@pytest.fixture
def container(monkeypatch):
    """Look like a container whose mounts are whatever the test puts in the set."""
    mounts = {"/", "/proc"}
    monkeypatch.setattr(secret_box, "_in_container", lambda: True)
    monkeypatch.setattr(secret_box, "_mount_points", lambda: mounts)
    return mounts


@pytest.mark.parametrize("create", [lambda: ensure_key(has_ciphertext=False), lambda: encrypt("x")])
def test_container_without_a_volume_creates_no_key(tmp_path, container, create):
    with pytest.raises(SecretKeyError, match="docker compose up -d --build backend"):
        create()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mounted", [lambda d: d, lambda d: d.parent])
def test_container_with_a_volume_creates_the_key(tmp_path, container, mounted):
    container.add(str(mounted(tmp_path.resolve())))
    ensure_key(has_ciphertext=False)
    assert (tmp_path / "master.key").exists()


def test_container_with_env_key_needs_no_volume(tmp_path, container, monkeypatch):
    monkeypatch.setenv("MARTY_SECRET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    ensure_key(has_ciphertext=False)
    assert decrypt(encrypt("hunter2")) == "hunter2"


def test_host_needs_no_mount(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_box, "_in_container", lambda: False)
    monkeypatch.setattr(secret_box, "_mount_points", lambda: {"/"})
    ensure_key(has_ciphertext=False)
    assert (tmp_path / "master.key").exists()


def test_key_creation_interrupted_before_disk_leaves_nothing(tmp_path, monkeypatch):
    def fail(fd):
        raise OSError("disk full")

    monkeypatch.setattr(secret_box.os, "fsync", fail)
    with pytest.raises(OSError):
        encrypt("x")
    assert list(tmp_path.iterdir()) == []


def test_key_creation_syncs_the_file_and_its_directory(tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(secret_box.os, "fsync", lambda fd: synced.append(os.fstat(fd).st_mode))
    encrypt("x")
    assert [stat.S_ISDIR(mode) for mode in synced] == [False, True]
    assert [path.name for path in tmp_path.iterdir()] == ["master.key"]


def test_key_created_meanwhile_is_kept(tmp_path):
    key = Fernet.generate_key()
    (tmp_path / "master.key").write_bytes(key)
    assert secret_box._create_key() == key
    assert (tmp_path / "master.key").read_bytes() == key
    assert [path.name for path in tmp_path.iterdir()] == ["master.key"]
