"""Which storage statements and CSVs go to: a Google Cloud bucket or the local disk."""

from typing import Literal, Union

from src.services.cloud_storage.gcs_service import GoogleCloudStorageService
from src.services.cloud_storage.local_storage import LocalStorageService
from src.utils.settings import get_settings


class StorageConfigError(ValueError):
    pass


def storage_backend() -> Literal["local", "gcs"]:
    """
    ``STORAGE_BACKEND``, with "auto" meaning the bucket if one is configured.

    A half-configured bucket is an error rather than local disk, so that files
    never end up split between the two.
    """
    settings = get_settings()
    mode = (settings.STORAGE_BACKEND or "").strip().lower() or "auto"
    project = (settings.GOOGLE_CLOUD_PROJECT_ID or "").strip()
    bucket = (settings.GOOGLE_CLOUD_BUCKET_NAME or "").strip()
    if mode == "local":
        return "local"
    if mode not in ("auto", "gcs"):
        raise StorageConfigError(f"STORAGE_BACKEND must be auto, local or gcs, not {mode!r}")
    if project and bucket:
        return "gcs"
    if mode == "auto" and not project and not bucket:
        return "local"
    raise StorageConfigError(
        "Google Cloud Storage needs both GOOGLE_CLOUD_PROJECT_ID and GOOGLE_CLOUD_BUCKET_NAME. "
        "Set both, or neither to store files on this server."
    )


def get_storage() -> Union[LocalStorageService, GoogleCloudStorageService]:
    return GoogleCloudStorageService() if storage_backend() == "gcs" else LocalStorageService()
