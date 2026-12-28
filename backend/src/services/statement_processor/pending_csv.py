"""Extracted CSVs that never reached cloud storage, kept so they need not be extracted again.

A kept copy lives at PENDING_DIR / <its intended cloud path>. The CSV of a held
statement is kept under ``held/``, apart from those whose rows may be saved.
"""

import shutil
from pathlib import Path
from typing import Any, List, Optional

from src.services.database_manager.operations import StatementLogOperations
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


def discard(log_key: str) -> None:
    for path in find(log_key) + find_held(log_key):
        path.unlink(missing_ok=True)


def may_upload(log: Optional[dict]) -> bool:
    """Whether the statement's kept CSV passed the check. One kept before there was a check did not."""
    return bool(log) and log["status"] != "held" and (log["reconciliation"] or {}).get("reason") == "matched"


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
            allowed, status, column = may_upload(log), "csv_stored", "csv_cloud_path"
        if not allowed:
            logger.warning(f"Not uploading kept CSV {cloud_path}: it does not match the statement's last check")
            return None
        result = cloud_storage.upload_file(
            local_file_path=str(path), cloud_path=cloud_path, content_type="text/csv"
        )
        if not result.get("success"):
            logger.warning(f"Failed to upload kept CSV {cloud_path}: {result.get('error')}")
            return None
        # Keep the copy until the log points at the uploaded file.
        if await StatementLogOperations.update_status(path.stem, status, **{column: cloud_path}, job_id=job_id):
            path.unlink()
        return cloud_path
    except Exception:
        logger.warning(f"Failed to upload kept CSV {cloud_path}", exc_info=True)
        return None
