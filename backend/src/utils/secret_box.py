"""
Encryption for credentials stored in the database (Fernet).

Encrypted values look like ``enc:v1:<token>``. The key comes from
``MARTY_SECRET_KEY`` or, failing that, from ``DATA_DIR/master.key``.
Neither keys nor plaintext values are ever logged or put in error messages.
"""
from __future__ import annotations

import os
import re
import tempfile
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


def _in_container() -> bool:
    markers = ("/.dockerenv", "/run/.containerenv")
    return any(map(os.path.exists, markers)) or "KUBERNETES_SERVICE_HOST" in os.environ


def _mount_points() -> set[str]:
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return set()
    # The fifth field; spaces and the like are octal escapes.
    return {
        re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4])
        for line in lines
    }


def _on_mount(directory: Path) -> bool:
    """Whether a volume or bind mount holds ``directory``; "/" does not count."""
    target = directory.resolve()
    mounts = _mount_points() - {"/"}
    return any(str(path) in mounts for path in (target, *target.parents))


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _create_key() -> bytes:
    path = _key_path()
    if _in_container() and not _on_mount(path.parent):
        raise SecretKeyError(
            f"Refusing to create an encryption key: {path.parent} is not a volume, so the "
            "key, and every secret encrypted with it, would be lost when this container "
            "is recreated. Run `docker compose up -d --build backend` (with the -f files "
            "you deploy with), or set MARTY_SECRET_KEY."
        )
    created_directory = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if created_directory:
        _fsync_directory(path.parent.parent)
    key = Fernet.generate_key()
    # Written in full under another name (mode 0600) before it appears as the key.
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{KEY_FILE_NAME}.")
    try:
        with os.fdopen(fd, "wb") as key_file:
            key_file.write(key)
            key_file.flush()
            os.fsync(key_file.fileno())
        try:
            os.link(temporary, path)  # never overwrites a key
        except FileExistsError:
            key = path.read_bytes().strip()
    finally:
        os.unlink(temporary)
    _fsync_directory(path.parent)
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
