"""Account slugs, parser keys and encryption of stored statement passwords."""
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from src.services.accounts import passwords
from src.services.accounts.keys import (
    ALERT_PARSER_KEYS,
    PARSER_KEYS,
    make_slug,
    parser_key_for_existing,
)
from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.operations import AccountOperations
from src.utils import secret_box
from src.utils.password_manager import BankPasswordManager
from src.utils.settings import get_settings

# Bound at import, before conftest stubs the startup step for the session.
prepare_statement_passwords = passwords.prepare_statement_passwords


@pytest.mark.parametrize("nickname,slug", [
    ("SBI Savings Account", "sbi_savings"), ("Cashback SBI Credit Card", "cashback_sbi"),
    ("Yes Bank Savings Account", "yes_bank_savings"), ("Amazon Pay ICICI Credit Card", "amazon_pay_icici"),
    ("Axis Atlas Credit Card", "axis_atlas"), ("Axis Bank Savings Account", "axis_bank_savings"),
    ("Swiggy HDFC Credit Card", "swiggy_hdfc"),
])
def test_existing_nicknames_keep_their_keys(nickname, slug):
    assert make_slug(nickname, set()) == slug
    assert parser_key_for_existing(nickname) == slug


def test_bare_sbi_alias():
    assert parser_key_for_existing("SBI") == "sbi_savings"
    # The slug stays what today's filenames use.
    assert make_slug("SBI", set()) == "sbi"


def test_new_bank_has_no_parser_and_collisions_suffix():
    assert parser_key_for_existing("Axis Neo Credit Card") is None
    assert make_slug("Axis Atlas Credit Card", {"axis_atlas"}) == "axis_atlas_2"
    assert make_slug("A/B  Card!", set()) == "a_b_card"


def test_slug_suffix_skips_every_taken_value_and_is_never_empty():
    assert make_slug("Axis Atlas Credit Card", {"axis_atlas", "axis_atlas_2"}) == "axis_atlas_3"
    assert make_slug("!!!", set()) == "account"


def test_parser_key_sets():
    assert PARSER_KEYS == {
        "amazon_pay_icici", "axis_atlas", "axis_bank_savings", "cashback_sbi",
        "sbi_savings", "swiggy_hdfc", "yes_bank_savings",
    }
    assert ALERT_PARSER_KEYS == PARSER_KEYS - {"sbi_savings"}


@pytest.fixture
def key_dir(tmp_path, monkeypatch, scratch_db):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MARTY_SECRET_KEY", raising=False)
    get_settings.cache_clear()
    return tmp_path


async def _insert_account(slug: str, password: str, is_active: bool = True) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            text("""
                INSERT INTO accounts (account_number, account_type, bank_name, slug,
                                      statement_sender, statement_password, is_active)
                VALUES ('1', 'savings', 'Bank', :slug, :sender, :password, :is_active)
            """),
            {"slug": slug, "sender": f"{slug}@bank.in", "password": password, "is_active": is_active},
        )
        await session.commit()


async def _stored_password(slug: str) -> str:
    return (await AccountOperations.get_account_by_slug(slug))["statement_password"]


async def test_plaintext_passwords_are_encrypted_once(key_dir):
    await _insert_account("one", "hunter2")

    assert await AccountOperations.encrypt_plaintext_passwords() == 1
    stored = await _stored_password("one")
    assert secret_box.is_encrypted(stored) and "hunter2" not in stored
    assert await AccountOperations.encrypt_plaintext_passwords() == 0
    assert await _stored_password("one") == stored

    manager = BankPasswordManager()
    assert await manager.get_password_for_sender_async("one@bank.in") == "hunter2"


async def test_inactive_accounts_are_encrypted_and_found_by_slug(key_dir):
    await _insert_account("closed", "hunter2", is_active=False)

    assert await AccountOperations.encrypt_plaintext_passwords() == 1
    account = await AccountOperations.get_account_by_slug("closed")
    assert secret_box.is_encrypted(account["statement_password"])
    assert await AccountOperations.get_account_by_slug("missing") is None


async def test_decrypt_stored_passwords_restores_plaintext(key_dir):
    await _insert_account("one", "hunter2")
    await AccountOperations.encrypt_plaintext_passwords()

    assert await AccountOperations.decrypt_stored_passwords() == 1
    assert await _stored_password("one") == "hunter2"
    assert await AccountOperations.decrypt_stored_passwords() == 0


async def test_startup_encrypts_existing_passwords(key_dir):
    await _insert_account("one", "hunter2")

    await prepare_statement_passwords()

    assert (key_dir / "master.key").exists()
    assert secret_box.is_encrypted(await _stored_password("one"))


async def test_startup_without_the_key_fails_and_creates_none(key_dir):
    await _insert_account("one", "hunter2")
    await prepare_statement_passwords()
    (key_dir / "master.key").unlink()

    with pytest.raises(secret_box.SecretKeyError):
        await prepare_statement_passwords()
    assert not (key_dir / "master.key").exists()


async def test_startup_with_a_different_key_fails(key_dir):
    await _insert_account("one", "hunter2")
    await prepare_statement_passwords()
    (key_dir / "master.key").write_bytes(Fernet.generate_key())
    await _insert_account("two", "swordfish")

    with pytest.raises(secret_box.SecretKeyError):
        await prepare_statement_passwords()
    # Nothing gets encrypted with the wrong key.
    assert await _stored_password("two") == "swordfish"


async def test_app_startup_prepares_passwords(key_dir, monkeypatch):
    from main import app, lifespan

    monkeypatch.setattr(passwords, "prepare_statement_passwords", prepare_statement_passwords)
    await _insert_account("one", "hunter2")

    async with lifespan(app):
        assert secret_box.is_encrypted(await _stored_password("one"))
