"""Startup handling of the statement passwords stored on accounts."""
from __future__ import annotations

from src.services.database_manager.operations import AccountOperations
from src.services.email_ingestion.credential_store import encrypted_samples
from src.utils.logger import get_logger
from src.utils.secret_box import decrypt, ensure_key

logger = get_logger(__name__)


async def prepare_statement_passwords() -> None:
    """
    Check the encryption key, then encrypt any password still in plaintext.

    Raises SecretKeyError, before writing anything, if any encrypted secret
    (statement password, Gmail token or client secret, model provider key) exists and the key is
    missing or is not the one that encrypted it.
    """
    samples = await encrypted_samples()
    password_sample = await AccountOperations.get_encrypted_password_sample()
    if password_sample is not None:
        samples.append(password_sample)
    ensure_key(has_ciphertext=bool(samples))
    for sample in samples:
        decrypt(sample)
    count = await AccountOperations.encrypt_plaintext_passwords()
    if count:
        logger.info("Encrypted %d stored statement passwords", count)
