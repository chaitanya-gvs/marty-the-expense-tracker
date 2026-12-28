"""
Turn stored statement passwords back into plaintext, to roll back to code
that cannot read encrypted ones.

Usage (stop the backend first; a start of the new code encrypts them again):
    poetry run python scripts/decrypt_statement_passwords.py
    poetry run alembic downgrade o0p1q2r3s4t5

Needs the same MARTY_SECRET_KEY or DATA_DIR/master.key as the backend.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# Ensure backend src is on path when run as script
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.services.database_manager.connection import close_engine
from src.services.database_manager.operations import AccountOperations


async def main() -> None:
    try:
        count = await AccountOperations.decrypt_stored_passwords()
        print(f"Decrypted {count} statement passwords.")
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
