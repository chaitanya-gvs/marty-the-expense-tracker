"""Statements and CSVs on the server's own disk, under the same keys as in the bucket."""

import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Union

from src.utils import secret_box
from src.utils.logger import get_logger
from src.utils.settings import get_settings

logger = get_logger(__name__)


class LocalStorageService:
    """The same operations as ``GoogleCloudStorageService``, on a folder.

    A file's key is its path under ``root``. Names starting with "." are not
    files: that is what a write in progress is called.
    """

    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else Path(get_settings().DATA_DIR) / "files"

    def _path(self, key: str) -> Path:
        parts = key.split("/")
        if not all(part and not part.startswith(".") for part in parts):
            raise ValueError(f"Not a storage key: {key!r}")
        path = self.root.joinpath(*parts)
        if not path.resolve().is_relative_to(self.root.resolve()):
            raise ValueError(f"Storage key leads outside the storage folder: {key!r}")
        return path

    def upload_file(
        self,
        local_file_path: Union[str, Path],
        cloud_path: str,
        content_type: Optional[str] = None,
        metadata: Optional[Dict[str, str]] = None,
    ) -> Dict[str, any]:
        try:
            source = Path(local_file_path)
            if not source.exists():
                return {"success": False, "error": f"Local file not found: {source}"}
            target = self._path(cloud_path)
            if secret_box._in_container() and not secret_box._on_mount(self.root.parent):
                return {
                    "success": False,
                    "error": f"{self.root.parent} is not a volume, so stored files would be lost "
                             "when this container is recreated",
                }
            target.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".upload-")
            os.close(handle)
            try:
                shutil.copyfile(source, temporary)
                # On disk before it takes its name, so a power cut leaves no empty file.
                with open(temporary, "rb") as written:
                    os.fsync(written.fileno())
                os.replace(temporary, target)
                secret_box._fsync_directory(target.parent)
            finally:
                Path(temporary).unlink(missing_ok=True)
            logger.info(f"Stored {source.name} as {cloud_path}")
            return {"success": True, "cloud_path": cloud_path, "size": target.stat().st_size, "etag": None}
        except Exception as e:
            logger.error(f"Failed to store {local_file_path}", exc_info=True)
            return {"success": False, "error": str(e)}

    def download_file(self, cloud_path: str, local_file_path: Union[str, Path]) -> Dict[str, any]:
        try:
            source = self._path(cloud_path)
            if not source.is_file():
                return {"success": False, "error": f"File not found in storage: {cloud_path}"}
            target = Path(local_file_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            return {"success": True, "local_path": str(target), "size": target.stat().st_size}
        except Exception as e:
            logger.error(f"Failed to read {cloud_path}", exc_info=True)
            return {"success": False, "error": str(e)}

    def download_to_temp_file(self, cloud_path: str) -> Dict[str, any]:
        handle, name = tempfile.mkstemp(suffix=Path(cloud_path).suffix)
        os.close(handle)
        temp = Path(name)
        result = self.download_file(cloud_path, temp)
        if not result["success"]:
            temp.unlink(missing_ok=True)
            return result
        return {
            "success": True,
            "temp_path": name,
            "size": result["size"],
            "cleanup": lambda: temp.unlink(missing_ok=True),
        }

    def file_exists(self, cloud_path: str) -> bool:
        try:
            return self._path(cloud_path).is_file()
        except ValueError:
            return False

    def list_names(self, prefix: str = "") -> List[str]:
        """Every key starting with ``prefix``, sorted. Raises if the folder cannot be read."""

        def fail(error: OSError):
            if not isinstance(error, FileNotFoundError):
                raise error

        # Only the folder the prefix names needs walking. Links are not followed.
        folder = prefix.rpartition("/")[0]
        start = self._path(folder) if folder else self.root
        names = []
        for directory, _, files in os.walk(start, onerror=fail):
            for file in files:
                path = Path(directory) / file
                key = path.relative_to(self.root).as_posix()
                if key.startswith(prefix) and not file.startswith(".") and not path.is_symlink():
                    names.append(key)
        return sorted(names)

    def list_files(self, prefix: str = "", max_results: int = 1000) -> List[Dict[str, any]]:
        try:
            files = []
            for key in self.list_names(prefix)[:max_results]:
                stat = (self.root / key).stat()
                changed = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                files.append({
                    "name": key, "size": stat.st_size, "created": changed, "updated": changed,
                    "content_type": None, "etag": None,
                })
            return files
        except Exception:
            logger.error(f"Failed to list files with prefix {prefix}", exc_info=True)
            return []
