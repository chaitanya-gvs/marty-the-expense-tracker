"""Extracted CSVs that never reached cloud storage, kept so they need not be extracted again.

A kept copy lives at PENDING_DIR / <its intended cloud path>. The CSV of a held
statement is kept under ``held/``, apart from those whose rows may be saved. One
whose check is not in the log yet waits under ``unrecorded/``, next to the check.
"""

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.services.database_manager.operations import StatementLogOperations
from src.services.statement_processor.reconciliation import rows_may_be_saved
from src.utils.logger import get_logger

logger = get_logger(__name__)

# Under backend/data, which is a persistent volume in production.
PENDING_DIR = Path(__file__).resolve().parents[3] / "data" / "pending_csv"


def keep(csv_file: str, cloud_path: str) -> None:
    target = PENDING_DIR / cloud_path
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(csv_file, target)


def find(log_key: str = "*") -> List[Path]:
    """Kept CSVs for one statement, or all of them, without those of held statements."""
    return sorted(PENDING_DIR.glob(f"*/extracted_data/{log_key}.csv"))


def find_held(log_key: str = "*") -> List[Path]:
    """Kept CSVs of held statements."""
    return sorted(PENDING_DIR.glob(f"*/held/{log_key}.csv"))


def find_unrecorded(log_key: str = "*") -> List[Path]:
    """The checks, each beside its CSV, that are not in the log yet."""
    return sorted(PENDING_DIR.glob(f"*/unrecorded/{log_key}.json"))


def discard(log_key: str) -> None:
    for path in find_unrecorded(log_key) + find(log_key) + find_held(log_key):
        path.unlink(missing_ok=True)
        if path.suffix == ".json":
            path.with_suffix(".csv").unlink(missing_ok=True)


def keep_unrecorded(
    csv_file: Optional[str], log_key: str, cloud_path: Optional[str], check: Dict[str, Any]
) -> None:
    """
    Keep a CSV with the ``record_check`` arguments that could not be written to the log.

    Without a CSV, because the extraction gave no rows, both paths are None.
    """
    folder = f"{Path(cloud_path).parts[0] if cloud_path else 'no_rows'}/unrecorded"
    if csv_file:
        keep(csv_file, f"{folder}/{log_key}.csv")
    note = PENDING_DIR / folder / f"{log_key}.json"
    note.parent.mkdir(parents=True, exist_ok=True)
    # Written whole or not at all; without it the CSV is ignored.
    partial = note.with_suffix(".partial")
    partial.write_text(json.dumps({"cloud_path": cloud_path, "check": check}))
    partial.replace(note)


async def record_unrecorded(log_key: str = "*") -> None:
    """Try again to write kept checks to the log. Their CSVs then wait to be uploaded."""
    for note in find_unrecorded(log_key):
        try:
            kept = json.loads(note.read_text())
            if kept["cloud_path"] and not note.with_suffix(".csv").exists():
                note.unlink()  # recorded: the CSV moves after that, and only its note was left
                continue
            await StatementLogOperations.record_check(note.stem, **kept["check"])
            if not kept["cloud_path"]:
                note.unlink()
                continue
            target = PENDING_DIR / kept["cloud_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            note.with_suffix(".csv").replace(target)
            note.unlink()
        except Exception:
            logger.warning(f"Failed to record the check of {note.stem}", exc_info=True)


async def upload(cloud_storage: Any, path: Path, job_id: Optional[str] = None) -> Optional[str]:
    """
    Upload a kept CSV and record it; return its cloud path, or None if it did not upload.

    A held statement's CSV only becomes its ``held_csv_path``.
    """
    cloud_path = path.relative_to(PENDING_DIR).as_posix()
    try:
        log = await StatementLogOperations.get_log(path.stem)
        if path.parent.name == "held":
            allowed, status, column = bool(log) and log["status"] == "held", "held", "held_csv_path"
        else:
            allowed, status, column = rows_may_be_saved(log), "csv_stored", "csv_cloud_path"
        if not allowed:
            logger.warning(f"Not uploading kept CSV {cloud_path}: it does not match the statement's last check")
            return None
        result = await asyncio.to_thread(
            cloud_storage.upload_file,
            local_file_path=str(path), cloud_path=cloud_path, content_type="text/csv",
        )
        if not result.get("success"):
            logger.warning(f"Failed to upload kept CSV {cloud_path}: {result.get('error')}")
            return None
        # Keep the copy until the log points at the uploaded file.
        if not await StatementLogOperations.update_status(path.stem, status, **{column: cloud_path}, job_id=job_id):
            return None
        path.unlink()
        return cloud_path
    except Exception:
        logger.warning(f"Failed to upload kept CSV {cloud_path}", exc_info=True)
        return None
