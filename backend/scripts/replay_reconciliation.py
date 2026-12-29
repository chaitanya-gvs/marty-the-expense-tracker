"""
Replay the reconciliation check over statements that have already been processed.

Read-only: no database, no uploads, no model calls. It prints amounts that
differ, never transaction descriptions.

Run from backend/:
    poetry run python scripts/replay_reconciliation.py [--months N] [--dir PATH]

Exit status is 0 only if at least one statement was replayed and all matched,
and every month could be listed.
"""
import argparse
import logging
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

# Run from backend/
sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ.setdefault("ENV_FILE", "configs/.env")
os.environ.setdefault("SECRETS_FILE", "configs/secrets/.env")

import pandas as pd  # noqa: E402 - must come after path setup

from src.services.accounts.keys import PARSER_KEYS, parser_key_for_existing  # noqa: E402
from src.services.orchestrator.transaction_standardizer import TransactionStandardizer  # noqa: E402
from src.services.statement_processor.reconciliation import Reconciliation, reconcile  # noqa: E402
from src.services.statement_processor.totals import read_totals  # noqa: E402

_STEM = re.compile(r"(?P<slug>.+)_(?P<date>\d{8})")


class LocalStorage:
    """A local copy of the bucket, with the two storage methods the replay uses."""

    def __init__(self, root: Path):
        self.root = root

    def list_files(self, prefix: str = "") -> list[dict]:
        folder = self.root / prefix  # iterdir, unlike glob, raises if it cannot be read
        return [{"name": f"{prefix}{p.name}"} for p in folder.iterdir() if p.is_file()] if folder.exists() else []

    def download_file(self, cloud_path: str, local_file_path: str | Path) -> dict:
        Path(local_file_path).parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(self.root / cloud_path, local_file_path)
        except OSError as e:
            return {"success": False, "error": str(e)}
        return {"success": True}


class CloudStorage:
    """The bucket. The service's own list_files returns [] on an error, which would hide statements."""

    def __init__(self, service):
        self.service = service

    def list_files(self, prefix: str = "") -> list[dict]:
        return [{"name": b.name} for b in self.service.client.list_blobs(self.service.bucket_name, prefix=prefix)]

    def download_file(self, cloud_path: str, local_file_path: str | Path) -> dict:
        return self.service.download_file(cloud_path, local_file_path)


def _cloud_storage():
    from src.services.cloud_storage.gcs_service import GoogleCloudStorageService

    return CloudStorage(GoogleCloudStorageService())


def month_folders(months: int, today: date) -> list[str]:
    """The last ``months`` folders, oldest first. A folder is the month before its email."""
    folders = []
    day = today
    for _ in range(months):
        day = day.replace(day=1) - timedelta(days=1)
        folders.append(f"{day:%Y-%m}")
    return folders[::-1]


@contextmanager
def _no_logging() -> Iterator[None]:
    """The parsers log descriptions and amounts they cannot use."""
    before = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(before)


def _by_stem(storage, prefix: str, suffix: str) -> dict[str, str]:
    names = (f["name"] for f in storage.list_files(prefix))
    return {Path(n).stem: n for n in names if n.lower().endswith(suffix)}


def _check(pdf: Path, csv: Path, parser_key: str) -> Reconciliation | None:
    """None if the parser got nothing out of a CSV that is unreadable or has rows."""
    rows = TransactionStandardizer().process_csv_file(csv, parser_key).to_dict("records")
    if not rows:
        try:
            if not pd.read_csv(csv).empty:
                return None
        except (pd.errors.EmptyDataError, pd.errors.ParserError, UnicodeDecodeError):
            return None
    return reconcile(rows, read_totals(pdf, parser_key))


def _replay(storage, pdf_name: str, csv_name: str, parser_key: str, workdir: Path) -> tuple[str, Reconciliation | None]:
    """The reason for one statement, and its figures if it got as far as the check."""
    local = []
    for name in (pdf_name, csv_name):
        target = workdir / name
        if not storage.download_file(name, target)["success"]:
            return "download_failed", None
        local.append(target)
    try:
        with _no_logging():
            result = _check(*local, parser_key)
    except Exception as e:  # its message could quote a row
        return f"error:{type(e).__name__}", None
    return (result.reason, result) if result else ("parse_failed", None)


def _difference(printed: Decimal | None, extracted: Decimal | None) -> str:
    return "-" if printed is None or extracted is None else f"{printed - extracted:.2f}"


def _figures(result: Reconciliation | None) -> str:
    """Printed minus extracted; "-" where there is nothing to compare."""
    if result is None:
        return "debit=- credit=- net=-"
    return (
        f"debit={_difference(result.printed_debits, result.extracted_debits)} "
        f"credit={_difference(result.printed_credits, result.extracted_credits)} "
        f"net={_difference(result.printed_change, result.extracted_change)}"
    )


def run(storage, months: int, today: date | None = None) -> int:
    reasons: dict[str, Counter] = {}
    skipped: Counter = Counter()
    failed_listings = 0
    with tempfile.TemporaryDirectory(prefix="replay-") as workdir:
        for month in month_folders(months, today or date.today()):
            try:
                pdfs = _by_stem(storage, f"{month}/unlocked_statements/", ".pdf")
                csvs = _by_stem(storage, f"{month}/extracted_data/", ".csv")
            except Exception as e:  # nothing from a statement can be in it
                print(f"{month}: listing failed ({type(e).__name__}: {e})")
                failed_listings += 1
                continue
            if not pdfs and not csvs:
                print(f"{month}: no files")
            for stem in sorted(pdfs.keys() | csvs.keys()):
                match = _STEM.fullmatch(stem)
                slug = match["slug"] if match else None
                # parser_key_for_existing knows the old names, such as "sbi".
                parser_key = slug if slug in PARSER_KEYS else parser_key_for_existing(slug or "")
                if not parser_key:
                    print(f"{month} {stem} skipped: no parser for this name")
                    skipped["no parser for this name"] += 1
                    continue
                day = match["date"]
                if stem not in pdfs or stem not in csvs:
                    missing = f"no {'PDF' if stem not in pdfs else 'CSV'}"
                    print(f"{month} {slug} {day} skipped: {missing}")
                    skipped[missing] += 1
                    continue
                reason, result = _replay(storage, pdfs[stem], csvs[stem], parser_key, Path(workdir))
                print(f"{month} {slug} {day} {reason} {_figures(result)}")
                reasons.setdefault(parser_key, Counter())[reason] += 1

    if reasons:
        print("\nPer bank:")
        for parser_key, counts in sorted(reasons.items()):
            failed = "".join(f", {n} {reason}" for reason, n in sorted(counts.items()) if reason != "matched")
            print(f"{parser_key}: {counts['matched']}/{counts.total()} matched{failed}")
    else:
        print("No statements replayed. Check the months, the directory or the storage credentials.")
    detail = ", ".join(f"{n} {why}" for why, n in sorted(skipped.items()))
    print(f"Skipped: {skipped.total()}" + (f" ({detail})" if detail else ""))
    if failed_listings:
        print(f"Listings failed: {failed_listings}. Those months were not checked.")
    all_matched = bool(reasons) and all(set(counts) == {"matched"} for counts in reasons.values())
    return 0 if all_matched and not failed_listings else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--months", type=int, default=6, help="month folders to replay, ending last month (default 6)")
    parser.add_argument("--dir", type=Path, help="replay a local copy laid out like the bucket, not the bucket")
    args = parser.parse_args(argv)
    if args.months < 1:
        parser.error("--months must be at least 1")
    if args.dir and not args.dir.is_dir():
        parser.error(f"not a directory: {args.dir}")
    return run(LocalStorage(args.dir) if args.dir else _cloud_storage(), args.months)


if __name__ == "__main__":
    sys.exit(main())
