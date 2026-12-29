"""
Replaying the reconciliation check over processed statements.

Storage is faked, the PDFs are synthetic and every amount is made up.
"""
from datetime import date
from pathlib import Path

import fitz
import pytest

from scripts import replay_reconciliation as replay

TODAY = date(2026, 2, 10)
SECRET = "MADE UP MERCHANT"


def _pdf(deposits="300.00", withdrawals="100.00", closing="1200.00") -> bytes:
    """A Yes Bank statement's summary line, opening at 1000.00."""
    with fitz.open() as doc:
        doc.new_page().insert_text(
            (20, 50),
            f"Opening Balance: 1,000.00 Total Deposits: {deposits} "
            f"Total Withdrawals: {withdrawals} Closing Balance: {closing}",
            fontsize=6,
        )
        return doc.tobytes()


def _csv(*rows) -> bytes:
    """Rows of (withdrawal, deposit)."""
    lines = ["Date,Description,Withdrawals,Deposits"]
    lines += [f"05/01/2026,{SECRET},{out},{into}" for out, into in rows]
    return ("\n".join(lines) + "\n").encode()


MATCHING = _csv(("100.00", ""), ("", "300.00"))


def _statement(month, name, pdf=None, csv=MATCHING) -> dict:
    files = {f"{month}/unlocked_statements/{name}.pdf": pdf or _pdf()}
    if csv is not None:
        files[f"{month}/extracted_data/{name}.csv"] = csv
    return files


class FakeStorage:
    def __init__(self, files, broken=()):
        self.files, self.broken = files, set(broken)
        self.downloaded_to: list[Path] = []

    def list_files(self, prefix=""):
        return [{"name": name} for name in self.files if name.startswith(prefix)]

    def download_file(self, cloud_path, local_file_path):
        if cloud_path in self.broken:
            return {"success": False, "error": "nope"}
        path = Path(local_file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.files[cloud_path])
        self.downloaded_to.append(path)
        return {"success": True}


def _run(files, capsys, months=6, **kwargs):
    storage = FakeStorage(files, **kwargs)
    code = replay.run(storage, months, today=TODAY)
    return code, capsys.readouterr().out, storage


def test_month_folders_end_at_the_previous_month():
    assert replay.month_folders(3, TODAY) == ["2025-11", "2025-12", "2026-01"]


def test_matching_statement(capsys):
    code, out, _ = _run(_statement("2026-01", "yes_bank_savings_20260203"), capsys)
    assert code == 0
    assert "2026-01 yes_bank_savings 20260203 matched debit=0.00 credit=0.00 net=0.00" in out
    assert "yes_bank_savings: 1/1 matched" in out


def test_mismatch_shows_each_difference_and_no_description(capsys):
    files = _statement("2026-01", "yes_bank_savings_20260203", csv=_csv(("", "300.00")))
    code, out, _ = _run(files, capsys)
    assert code == 1
    assert "mismatch debit=100.00 credit=0.00 net=-100.00" in out
    assert "yes_bank_savings: 0/1 matched, 1 mismatch" in out
    assert SECRET not in out


def test_unreadable_totals(capsys):
    files = _statement("2026-01", "yes_bank_savings_20260203", pdf=_pdf(closing="9.00"))
    code, out, _ = _run(files, capsys)
    assert code == 1
    assert "no_totals debit=- credit=- net=-" in out


@pytest.mark.parametrize("csv", [b"", b"Wrong,Columns\n1,2\n"])
def test_csv_the_parser_gets_nothing_from(capsys, csv):
    # An SBI card CSV without its columns standardizes to no rows at all.
    name = "cashback_sbi_20260203" if csv else "yes_bank_savings_20260203"
    code, out, _ = _run(_statement("2026-01", name, csv=csv), capsys)
    assert code == 1
    assert "parse_failed" in out


def test_files_that_cannot_be_replayed_are_listed(capsys):
    files = {
        **_statement("2026-01", "yes_bank_savings_20260203"),
        **_statement("2026-01", "yes_bank_savings_20260204", csv=None),
        "2026-01/extracted_data/splitwise_20260203.csv": b"date\n",
        "2026-01/extracted_data/axis_atlas_20260203.csv": b"DATE\n",
    }
    code, out, storage = _run(files, capsys)
    assert code == 0
    assert "2026-01 yes_bank_savings 20260204 skipped: no CSV" in out
    assert "2026-01 axis_atlas 20260203 skipped: no PDF" in out
    assert "2026-01 splitwise_20260203 skipped: no parser for this name" in out
    assert {p.name for p in storage.downloaded_to} == {
        "yes_bank_savings_20260203.pdf", "yes_bank_savings_20260203.csv",
    }


def test_failed_download(capsys):
    files = _statement("2026-01", "yes_bank_savings_20260203")
    code, out, _ = _run(files, capsys, broken=["2026-01/extracted_data/yes_bank_savings_20260203.csv"])
    assert code == 1
    assert "download_failed" in out


def test_unexpected_error_is_named_without_its_message(capsys, monkeypatch):
    def fail(*args):
        raise KeyError(SECRET)

    monkeypatch.setattr(replay, "read_totals", fail)
    code, out, _ = _run(_statement("2026-01", "yes_bank_savings_20260203"), capsys)
    assert code == 1
    assert "error:KeyError" in out
    assert SECRET not in out


def test_only_the_asked_months(capsys):
    files = {
        **_statement("2025-11", "yes_bank_savings_20251203"),
        **_statement("2026-01", "yes_bank_savings_20260203"),
    }
    _, out, _ = _run(files, capsys, months=2)
    assert "20260203" in out and "20251203" not in out
    assert "2025-12: no files" in out


def test_nothing_found_is_a_failure(capsys):
    code, out, _ = _run({}, capsys)
    assert code == 1
    assert "No statements replayed" in out


@pytest.mark.parametrize("folder", ["unlocked_statements", "extracted_data"])
def test_failed_listing_fails_the_run(capsys, folder):
    class Unlistable(FakeStorage):
        def list_files(self, prefix=""):
            if prefix == f"2025-12/{folder}/":
                raise ConnectionError("unreachable")
            return super().list_files(prefix)

    files = _statement("2026-01", "yes_bank_savings_20260203")
    code = replay.run(Unlistable(files), 2, today=TODAY)
    out = capsys.readouterr().out
    assert code == 1
    assert "2025-12: listing failed (ConnectionError: unreachable)" in out
    assert "2025-12: no files" not in out
    assert "yes_bank_savings: 1/1 matched" in out
    assert "Listings failed: 1" in out


def test_cloud_listing_raises_instead_of_returning_nothing():
    class Client:
        def list_blobs(self, bucket, prefix):
            raise PermissionError("denied")

    class Service:
        client, bucket_name = Client(), "bucket"

    with pytest.raises(PermissionError):
        replay.CloudStorage(Service()).list_files("2026-01/extracted_data/")


def test_cloud_storage_lists_and_downloads_through_the_service():
    class Blob:
        name = "2026-01/extracted_data/a.csv"

    class Client:
        def list_blobs(self, bucket, prefix):
            assert (bucket, prefix) == ("bucket", "2026-01/extracted_data/")
            return iter([Blob()])

    class Service:
        client, bucket_name = Client(), "bucket"

        def download_file(self, cloud_path, local_file_path):
            return {"success": True, "got": cloud_path}

    storage = replay.CloudStorage(Service())
    assert storage.list_files("2026-01/extracted_data/") == [{"name": Blob.name}]
    assert storage.download_file("x", "y")["got"] == "x"


def test_old_sbi_slug_is_the_sbi_savings_parser(capsys):
    csv = f"Date,Description,Amount\n05/01/2026,{SECRET}/CR/,300.00\n05/01/2026,{SECRET}/DR/,100.00\n".encode()
    _, out, _ = _run(_statement("2026-01", "sbi_20260203", csv=csv), capsys)
    assert "2026-01 sbi 20260203 no_totals" in out  # replayed; the PDF is not an SBI one
    assert "sbi_savings: 0/1 matched, 1 no_totals" in out


def test_skipped_statements_are_counted(capsys):
    files = {
        **_statement("2026-01", "yes_bank_savings_20260203"),
        **_statement("2026-01", "yes_bank_savings_20260204", csv=None),
        "2026-01/extracted_data/splitwise_20260203.csv": b"date\n",
    }
    _, out, _ = _run(files, capsys)
    assert "Skipped: 2 (1 no CSV, 1 no parser for this name)" in out


def test_dir_copy_error_fails_only_that_statement(tmp_path, capsys, monkeypatch):
    for day in ("20260203", "20260204"):
        for name, data in _statement("2026-01", f"yes_bank_savings_{day}").items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    copy = replay.shutil.copyfile

    def copyfile(source, target):
        if source.name == "yes_bank_savings_20260203.csv":
            raise PermissionError("denied")
        return copy(source, target)

    monkeypatch.setattr(replay.shutil, "copyfile", copyfile)
    assert replay.run(replay.LocalStorage(tmp_path), 1, today=TODAY) == 1
    out = capsys.readouterr().out
    assert "20260203 download_failed" in out
    assert "20260204 matched" in out


def test_downloads_are_removed(capsys):
    _, _, storage = _run(_statement("2026-01", "yes_bank_savings_20260203"), capsys)
    assert storage.downloaded_to and not any(p.exists() for p in storage.downloaded_to)


def test_dir_replays_a_local_copy_without_a_cloud_client(tmp_path, capsys, monkeypatch):
    def no_cloud():
        raise AssertionError("cloud client created")

    monkeypatch.setattr(replay, "_cloud_storage", no_cloud)
    month = replay.month_folders(1, date.today())[0]
    for name, data in _statement(month, "yes_bank_savings_20260203").items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    assert replay.main(["--dir", str(tmp_path), "--months", "1"]) == 0
    assert "yes_bank_savings: 1/1 matched" in capsys.readouterr().out
    assert len([p for p in tmp_path.rglob("*") if p.is_file()]) == 2


@pytest.mark.parametrize("argv", [["--months", "0"], ["--dir", "/no/such/directory"]])
def test_bad_arguments(argv):
    with pytest.raises(SystemExit) as error:
        replay.main(argv)
    assert error.value.code == 2
