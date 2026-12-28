"""Startup handling of the statement passwords stored on accounts."""
from __future__ import annotations

from src.services.database_manager.operations import AccountOperations
from src.utils.logger import get_logger
from src.utils.secret_box import decrypt, ensure_key

logger = get_logger(__name__)


async def prepare_statement_passwords() -> None:
    """
    Check the encryption key, then encrypt any password still in plaintext.

    Raises SecretKeyError, before writing anything, if encrypted passwords
    exist and the key is missing or is not the one that encrypted them.
    """
    sample = await AccountOperations.get_encrypted_password_sample()
    ensure_key(has_ciphertext=sample is not None)
    if sample is not None:
        decrypt(sample)
    count = await AccountOperations.encrypt_plaintext_passwords()
    if count:
        logger.info("Encrypted %d stored statement passwords", count)
