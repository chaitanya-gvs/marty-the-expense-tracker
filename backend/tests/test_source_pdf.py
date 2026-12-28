"""The statement PDF of a transaction is never another account's."""
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from src.apis.routes import transaction_read_routes as routes
from src.services.database_manager.connection import get_session_factory

PREFIX = "2026-11/unlocked_statements/"


class _Storage:
    def __init__(self, tmp_path, files):
        self.tmp_path, self.files, self.downloaded = tmp_path, files, None

    def file_exists(self, path):
        return path.removeprefix(PREFIX) in self.files

    def list_files(self, prefix="", max_results=1000):
        return [{"name": PREFIX + f} for f in self.files if (PREFIX + f).startswith(prefix)]

    def download_to_temp_file(self, path):
        self.downloaded = path.removeprefix(PREFIX)
        temp = self.tmp_path / "statement.pdf"
        temp.write_bytes(b"%PDF")
        return {"success": True, "temp_path": str(temp)}


async def _insert(slug, nickname):
    async with get_session_factory()() as session:
        await session.execute(
            text("""
                INSERT INTO accounts (account_number, account_type, bank_name, nickname, slug,
                                      statement_sender, statement_password, is_active)
                VALUES ('1', 'savings', 'Bank', :nickname, :slug, 's@bank.in', '', true)
            """),
            {"slug": slug, "nickname": nickname},
        )
        await session.commit()


async def _fetch(tmp_path, files, account):
    storage = _Storage(tmp_path, files)
    transaction = {"account": account, "transaction_date": "2026-11-05", "source_file": None}

    async def get_transaction(_id):
        return transaction

    with patch.object(routes, "GoogleCloudStorageService", lambda: storage), patch.object(
        routes.TransactionOperations, "get_transaction_by_id", get_transaction
    ):
        await routes.get_transaction_source_pdf("t1")
    return storage.downloaded


async def test_pdf_is_found_by_slug_after_a_rename(scratch_db, tmp_path):
    await _insert("axis", "Atlas, renamed")
    await _insert("axis_2", "Second")
    files = ["amazon_pay_icici_20261101.pdf", "axis_2_20261102.pdf", "axis_20261103.pdf"]

    assert await _fetch(tmp_path, files, "atlas, Renamed") == "axis_20261103.pdf"
    assert await _fetch(tmp_path, files, "Second") == "axis_2_20261102.pdf"


@pytest.mark.parametrize("account", ["Mine", "No such account"])
async def test_no_matching_pdf_is_not_replaced_by_another(scratch_db, tmp_path, account):
    await _insert("axis", "Mine")
    await _insert("axis_2", "Second")

    with pytest.raises(HTTPException) as error:
        await _fetch(tmp_path, ["axis_2_20261102.pdf", "yes_bank_20261101.pdf"], account)
    assert error.value.status_code == 404
