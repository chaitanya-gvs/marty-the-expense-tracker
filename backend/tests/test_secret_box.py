"""
Tests for the secret box (encryption of stored credentials).
Run from backend/ with: poetry run pytest tests/test_secret_box.py -v
"""
import pytest
from cryptography.fernet import Fernet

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
