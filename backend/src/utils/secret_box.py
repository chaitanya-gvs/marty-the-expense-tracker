"""
Encryption for credentials stored in the database (Fernet).

Encrypted values look like ``enc:v1:<token>``. The key comes from
``MARTY_SECRET_KEY`` or, failing that, from ``DATA_DIR/master.key``.
Neither keys nor plaintext values are ever logged or put in error messages.
"""
from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from src.utils.settings import get_settings


PREFIX = "enc:v1:"
KEY_FILE_NAME = "master.key"


class SecretKeyError(RuntimeError):
    """The encryption key is missing, malformed, or does not match the data."""


def _key_path() -> Path:
    return Path(get_settings().DATA_DIR) / KEY_FILE_NAME


def _load_key() -> bytes | None:
    env_key = get_settings().MARTY_SECRET_KEY
    if env_key:
        return env_key.encode()
    try:
        return _key_path().read_bytes().strip()
    except FileNotFoundError:
        return None


def _create_key() -> bytes:
    path = _key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    try:
        # O_EXCL: never overwrite a key; 0o600 from the moment the file exists.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes().strip()
    with os.fdopen(fd, "wb") as key_file:
        key_file.write(key)
    return key


def _fernet(key: bytes) -> Fernet:
    try:
        return Fernet(key)
    except ValueError:
        raise SecretKeyError(
            f"The encryption key (MARTY_SECRET_KEY or {_key_path()}) is not a valid Fernet key."
        ) from None


def is_encrypted(value: str) -> bool:
    return value.startswith(PREFIX)


def encrypt(plain: str) -> str:
    key = _load_key()
    if key is None:
        key = _create_key()
    return PREFIX + _fernet(key).encrypt(plain.encode()).decode()


def decrypt(value: str) -> str:
    """Decrypt an ``enc:v1:`` value; legacy unprefixed values are returned unchanged."""
    if not is_encrypted(value):
        return value
    key = _load_key()
    if key is None:
        raise SecretKeyError(
            f"No encryption key: set MARTY_SECRET_KEY or restore {_key_path()}."
        )
    try:
        return _fernet(key).decrypt(value.removeprefix(PREFIX).encode()).decode()
    except InvalidToken:
        raise SecretKeyError(
            "The encryption key does not match the stored data. "
            "Restore the original MARTY_SECRET_KEY or master.key."
        ) from None


def ensure_key(has_ciphertext: bool) -> None:
    """Check that a usable key exists, creating one only if nothing is encrypted yet."""
    key = _load_key()
    if key is None:
        if has_ciphertext:
            raise SecretKeyError(
                "Encrypted data exists but there is no key. "
                f"Set MARTY_SECRET_KEY or restore {_key_path()}."
            )
        key = _create_key()
    _fernet(key)
