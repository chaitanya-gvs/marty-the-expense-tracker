"""Extracted CSVs that never reached cloud storage, kept so they need not be extracted again.

A kept copy lives at PENDING_DIR / <its intended cloud path>.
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
    """Kept CSVs for one statement, or all of them."""
    return sorted(PENDING_DIR.glob(f"*/extracted_data/{log_key}.csv"))


def discard(log_key: str) -> None:
    for path in find(log_key):
        path.unlink(missing_ok=True)


async def upload(cloud_storage: Any, path: Path, job_id: Optional[str] = None) -> Optional[str]:
    """Upload a kept CSV and record it; return its cloud path, or None if it did not upload."""
    cloud_path = path.relative_to(PENDING_DIR).as_posix()
    try:
        result = cloud_storage.upload_file(
            local_file_path=str(path), cloud_path=cloud_path, content_type="text/csv"
        )
        if not result.get("success"):
            logger.warning(f"Failed to upload kept CSV {cloud_path}: {result.get('error')}")
            return None
        # Keep the copy until the log points at the uploaded file.
        if await StatementLogOperations.update_status(
            path.stem, "csv_stored", csv_cloud_path=cloud_path, job_id=job_id
        ):
            path.unlink()
        return cloud_path
    except Exception:
        logger.warning(f"Failed to upload kept CSV {cloud_path}", exc_info=True)
        return None
