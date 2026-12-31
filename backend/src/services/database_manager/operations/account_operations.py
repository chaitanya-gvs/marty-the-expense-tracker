from __future__ import annotations

from typing import Callable, List, Optional

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from ..connection import get_session_factory
from src.services.accounts.keys import PARSER_KEYS, make_slug
from src.utils.logger import get_logger
from src.utils.secret_box import PREFIX, decrypt, encrypt, is_encrypted

logger = get_logger(__name__)


class AccountError(Exception):
    """A change to an account that is refused; the message is safe to show."""

    status_code = 422


class AccountNotFoundError(AccountError):
    status_code = 404


class AccountConflictError(AccountError):
    status_code = 409


# Columns that create_account may write; update_account may also write is_active.
_EDITABLE = (
    "nickname", "bank_name", "account_type", "account_number", "statement_sender",
    "statement_password", "alert_sender", "statement_match", "parser_key",
    "billing_cycle_start",
)


def _addresses(account: dict) -> set[str]:
    senders = (account.get("statement_sender") or "").split(",")
    return {s.strip().lower() for s in senders if s.strip()}


def _match(account: dict) -> str:
    return (account.get("statement_match") or "").strip().lower()


def _indistinct(account: dict, other: dict) -> bool:
    """Whether a statement email could not be told to belong to one of the two."""
    if not _addresses(account) & _addresses(other):
        return False
    mine, theirs = _match(account), _match(other)
    # The resolver matches by substring; an empty match is inside every string.
    return mine in theirs or theirs in mine


def _check_account(account: dict, before: Optional[dict], others: List[dict]) -> None:
    """
    Raise if ``account`` (``before`` it was edited, None if new) is not allowed
    alongside ``others``, which include inactive accounts.
    """
    nickname = account.get("nickname") or ""
    # A new or reactivated account is checked in full, like a newcomer.
    joining = before is None or (account.get("is_active") and not before.get("is_active"))
    if joining or nickname != before.get("nickname"):
        if nickname.lower() == "splitwise":
            raise AccountError("'Splitwise' is reserved and cannot be used as a nickname")
        # Inactive accounts count: their history is filed under the nickname.
        if any((o.get("nickname") or "").strip().lower() == nickname.lower() for o in others):
            raise AccountConflictError(f"An account named '{nickname}' already exists")

    parser_key = account.get("parser_key")
    if (before is None or parser_key != before.get("parser_key")) and parser_key is not None:
        if parser_key not in PARSER_KEYS:
            raise AccountError(f"Unknown parser key '{parser_key}'")

    if not account.get("is_active", True):
        return
    if not joining and (_addresses(account), _match(account)) == (_addresses(before), _match(before)):
        return
    for other in others:
        if not other["is_active"] or not _indistinct(account, other):
            continue
        # Two accounts that already clashed are fixed one edit at a time.
        if not joining and _indistinct(before, other) and _match(account) and not _match(other):
            continue
        raise AccountConflictError(
            f"'{other['nickname']}' receives statements from the same address; "
            "give both accounts a statement match, neither containing the other"
        )


async def _lock_and_load(session) -> List[dict]:
    """All accounts, with other account writes held off until this transaction ends."""
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('accounts'))"))
    result = await session.execute(text("SELECT * FROM accounts"))
    return [dict(row._mapping) for row in result.fetchall()]


async def _rename_history(session, account_id, old: str, new: str) -> None:
    """Move everything filed under the nickname ``old`` to ``new``."""
    params = {"old": old, "new": new, "account_id": account_id}
    for statement in (
        "UPDATE transactions SET account = :new WHERE account = :old",
        "UPDATE review_queue SET account = :new WHERE account = :old",
        # Confirming a review item inserts raw_data, so it must carry the new name too.
        """UPDATE review_queue
           SET raw_data = jsonb_set(raw_data, '{account}', to_jsonb(CAST(:new AS text)))
           WHERE raw_data->>'account' = :old""",
        """UPDATE statement_processing_log SET account_nickname = :new
           WHERE account_id = :account_id OR account_nickname = :old""",
    ):
        await session.execute(text(statement), params)


class AccountOperations:
    """Operations for managing bank accounts"""

    @staticmethod
    async def get_all_accounts() -> List[dict]:
        """Get all active bank accounts"""
        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                result = await session.execute(
                    text("""
                        SELECT
                            id, account_number, account_type, bank_name, card_type,
                            nickname, notes, statement_sender, statement_password,
                            last_statement_date, last_processed_at, credit_limit,
                            available_credit, due_date, billing_cycle_start,
                            is_active, created_at, updated_at,
                            alert_sender, alert_last_processed_at,
                            slug, parser_key, statement_match
                        FROM accounts
                        WHERE is_active = true
                        ORDER BY account_type, bank_name
                    """)
                )
                rows = result.fetchall()
                accounts = [dict(row._mapping) for row in rows]
                logger.info("Retrieved %d active accounts", len(accounts))
                return accounts
        except Exception:
            logger.error("Failed to retrieve all accounts", exc_info=True)
            raise

    @staticmethod
    async def list_accounts(include_inactive: bool = False) -> List[dict]:
        """Accounts for management screens, optionally with deactivated ones."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    SELECT * FROM accounts
                    WHERE is_active = true OR :include_inactive
                    ORDER BY account_type, bank_name, nickname
                """), {"include_inactive": include_inactive}
            )
            return [dict(row._mapping) for row in result.fetchall()]

    @staticmethod
    async def create_account(fields: dict) -> dict:
        """Insert an account, assigning its slug and encrypting the password."""
        values = {column: fields.get(column) for column in _EDITABLE}
        session_factory = get_session_factory()
        async with session_factory() as session:
            others = await _lock_and_load(session)
            _check_account(values, None, others)
            # 'splitwise' names the Splitwise source, not a bank account.
            values["slug"] = make_slug(
                values["nickname"], {o["slug"] for o in others} | {"splitwise"}
            )
            # A cash account has no statement password; keep it empty, not an encrypted blank.
            values["statement_password"] = (
                encrypt(values["statement_password"]) if values["statement_password"] else ""
            )
            values["statement_sender"] = values["statement_sender"] or ""
            columns = ", ".join(values)
            placeholders = ", ".join(f":{column}" for column in values)
            result = await session.execute(
                text(f"""
                    INSERT INTO accounts ({columns}, is_active)
                    VALUES ({placeholders}, true)
                    RETURNING *
                """), values
            )
            row = dict(result.fetchone()._mapping)
            await session.commit()
            logger.info("Created account %s", row["slug"])
            return row

    @staticmethod
    async def update_account(account_id, fields: dict) -> dict:
        """
        Change the given fields of an account. A new nickname is applied to the
        account's history in the same transaction; the slug never changes.
        """
        changes = {c: fields[c] for c in (*_EDITABLE, "is_active") if c in fields}
        session_factory = get_session_factory()
        async with session_factory() as session:
            accounts = await _lock_and_load(session)
            before = next((a for a in accounts if str(a["id"]) == str(account_id)), None)
            if before is None:
                raise AccountNotFoundError("Account not found")
            if not changes:
                return before
            others = [a for a in accounts if a is not before]
            _check_account({**before, **changes}, before, others)
            if "statement_password" in changes:
                changes["statement_password"] = encrypt(changes["statement_password"])

            old, new = before["nickname"], changes.get("nickname", before["nickname"])
            try:
                if old and new != old:
                    await _rename_history(session, before["id"], old, new)
                assignments = ", ".join(f"{column} = :{column}" for column in changes)
                result = await session.execute(
                    text(f"""
                        UPDATE accounts SET {assignments}, updated_at = CURRENT_TIMESTAMP
                        WHERE id = :account_id
                        RETURNING *
                    """), {**changes, "account_id": before["id"]}
                )
                row = dict(result.fetchone()._mapping)
                await session.commit()
            except IntegrityError:
                # Unresolved review items are unique per account name.
                logger.warning("Update of account %s violates a constraint", before["slug"])
                raise AccountConflictError(
                    f"History already filed under '{new}' clashes with this account's; "
                    "choose another nickname or resolve the pending review items"
                ) from None
            logger.info("Updated account %s: %s", row["slug"], ", ".join(changes))
            return row

    @staticmethod
    async def deactivate_account(account_id) -> bool:
        """Hide an account from processing; its row and history remain."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    UPDATE accounts SET is_active = false, updated_at = CURRENT_TIMESTAMP
                    WHERE id = :account_id
                """), {"account_id": account_id}
            )
            await session.commit()
            return result.rowcount > 0

    @staticmethod
    async def get_accounts_by_type(account_type: str) -> List[dict]:
        """Get accounts by type (credit_card, savings, current)"""
        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                result = await session.execute(
                    text("""
                        SELECT * FROM accounts
                        WHERE account_type = :account_type AND is_active = true
                        ORDER BY bank_name
                    """), {"account_type": account_type}
                )
                rows = result.fetchall()
                accounts = [dict(row._mapping) for row in rows]
                logger.info("Retrieved %d accounts of type %s", len(accounts), account_type)
                return accounts
        except Exception:
            logger.error("Failed to retrieve accounts by type %s", account_type, exc_info=True)
            raise

    @staticmethod
    async def get_credit_cards() -> List[dict]:
        """Get all credit card accounts"""
        return await AccountOperations.get_accounts_by_type("credit_card")

    @staticmethod
    async def get_bank_accounts() -> List[dict]:
        """Get all savings and current accounts"""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    SELECT * FROM accounts
                    WHERE account_type IN ('savings', 'current') AND is_active = true
                    ORDER BY account_type, bank_name
                """)
            )
            rows = result.fetchall()
            return [dict(row._mapping) for row in rows]

    @staticmethod
    async def get_account_by_statement_sender(email: str) -> Optional[dict]:
        """Get account by statement sender email (handles comma-separated senders).

        Matches by exact address after splitting each account's comma-separated
        statement_sender on ',' — NOT a substring LIKE, which would wrongly match
        e.g. "statements@axis.bank.in" against "cc.statements@axis.bank.in".
        """
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("SELECT * FROM accounts WHERE is_active = true")
            )
            email_lower = email.strip().lower()
            if not email_lower:
                return None  # accounts without statements (cash) have an empty sender
            for row in result.fetchall():
                account = dict(row._mapping)
                senders = [s.strip().lower() for s in (account.get("statement_sender") or "").split(",")]
                if email_lower in senders:
                    return account
            return None

    @staticmethod
    async def get_account_by_id(account_id: str) -> Optional[dict]:
        """Get account by ID"""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    SELECT * FROM accounts
                    WHERE id = :account_id AND is_active = true
                """), {"account_id": account_id}
            )
            row = result.fetchone()
            return dict(row._mapping) if row else None

    @staticmethod
    async def get_account_by_slug(slug: str) -> Optional[dict]:
        """Get account by slug, including inactive ones (their history remains)."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("SELECT * FROM accounts WHERE slug = :slug"), {"slug": slug}
            )
            row = result.fetchone()
            return dict(row._mapping) if row else None

    @staticmethod
    async def get_slugs_by_nickname(nickname: str) -> List[tuple[str, List[str]]]:
        """
        (slug, longer slugs that start with it) for each account with this
        nickname, active ones first.
        """
        session_factory = get_session_factory()
        async with session_factory() as session:
            rows = (await session.execute(
                text("SELECT slug, nickname FROM accounts ORDER BY is_active DESC NULLS LAST")
            )).fetchall()
        wanted = nickname.strip().lower()
        return [
            (row.slug, [other.slug for other in rows if other.slug.startswith(f"{row.slug}_")])
            for row in rows
            if (row.nickname or "").strip().lower() == wanted
        ]

    @staticmethod
    async def get_encrypted_password_sample() -> Optional[str]:
        """One encrypted statement password, or None if none is encrypted."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    SELECT statement_password FROM accounts
                    WHERE starts_with(statement_password, :prefix)
                    LIMIT 1
                """), {"prefix": PREFIX}
            )
            return result.scalar_one_or_none()

    @staticmethod
    async def encrypt_plaintext_passwords() -> int:
        """Encrypt every plaintext statement password; returns how many."""
        return await AccountOperations._rewrite_passwords(
            lambda stored: encrypt(stored) if stored and not is_encrypted(stored) else stored
        )

    @staticmethod
    async def decrypt_stored_passwords() -> int:
        """Reverse of encrypt_plaintext_passwords, for rolling back to old code."""
        return await AccountOperations._rewrite_passwords(decrypt)

    @staticmethod
    async def _rewrite_passwords(convert: Callable[[str], str]) -> int:
        """Apply ``convert`` to all stored passwords in one transaction."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("SELECT id, statement_password FROM accounts")
            )
            changed = 0
            for account_id, stored in result.fetchall():
                new = convert(stored)
                if new == stored:
                    continue
                await session.execute(
                    text("""
                        UPDATE accounts
                        SET statement_password = :password, updated_at = CURRENT_TIMESTAMP
                        WHERE id = :account_id
                    """), {"password": new, "account_id": account_id}
                )
                changed += 1
            await session.commit()
            return changed

    @staticmethod
    async def update_last_statement_date(account_id: str, statement_date) -> bool:
        """Update the last statement date for an account"""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    UPDATE accounts
                    SET last_statement_date = :statement_date,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = :account_id
                """), {
                    "account_id": account_id,
                    "statement_date": statement_date
                }
            )
            await session.commit()
            return result.rowcount > 0

    @staticmethod
    async def update_alert_last_processed_at(account_id: str) -> bool:
        """Update the alert last processed timestamp for an account"""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    UPDATE accounts
                    SET alert_last_processed_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = :account_id
                """), {"account_id": account_id}
            )
            await session.commit()
            return result.rowcount > 0

    @staticmethod
    async def update_last_processed_at(account_id: str) -> bool:
        """Update the last processed timestamp for an account"""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    UPDATE accounts
                    SET last_processed_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = :account_id
                """), {"account_id": account_id}
            )
            await session.commit()
            return result.rowcount > 0

    @staticmethod
    async def get_all_statement_senders() -> List[str]:
        """Statement senders of active accounts that have a parser."""
        session_factory = get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                text("""
                    SELECT DISTINCT statement_sender
                    FROM accounts
                    WHERE statement_sender IS NOT NULL
                    AND statement_sender != ''
                    AND is_active = true
                    AND parser_key IS NOT NULL
                    ORDER BY statement_sender
                """)
            )
            rows = result.fetchall()
            return [row[0] for row in rows if row[0]]

    @staticmethod
    async def get_statement_account_date_stats() -> dict:
        """Aggregate last_statement_date across active statement-sender accounts that have a parser.

        Used by StatementWorkflow._calculate_date_range() to compute a
        data-driven search window. Returns a dict with:
            - min_last_statement_date: MIN(last_statement_date) across active
              statement-sender accounts, or None if there are no such accounts
              or none has ever been processed
            - account_count: number of active statement-sender accounts
            - null_count: how many of those have never been processed
              (last_statement_date IS NULL)
        """
        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                result = await session.execute(
                    text("""
                        SELECT
                            MIN(last_statement_date) AS min_last_statement_date,
                            COUNT(*) AS account_count,
                            COUNT(*) FILTER (WHERE last_statement_date IS NULL) AS null_count
                        FROM accounts
                        WHERE is_active = true
                          AND statement_sender IS NOT NULL
                          AND statement_sender != ''
                          AND parser_key IS NOT NULL
                    """)
                )
                row = result.fetchone()
                stats = dict(row._mapping)
                logger.info(
                    "Statement account date stats: %d accounts, %d never processed, min=%s",
                    stats["account_count"], stats["null_count"], stats["min_last_statement_date"],
                )
                return stats
        except Exception:
            logger.error("Failed to retrieve statement account date stats", exc_info=True)
            raise

# Convenience functions for backward compatibility
async def get_all_bank_accounts() -> List[dict]:
    """Get all bank accounts (backward compatibility)"""
    return await AccountOperations.get_all_accounts()


async def get_credit_card_accounts() -> List[dict]:
    """Get all credit card accounts (backward compatibility)"""
    return await AccountOperations.get_credit_cards()


async def get_account_by_email(email: str) -> Optional[dict]:
    """Get account by statement sender email (backward compatibility)"""
    return await AccountOperations.get_account_by_statement_sender(email)
