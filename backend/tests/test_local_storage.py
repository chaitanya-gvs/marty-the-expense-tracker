"""Storage on the server's own disk, and which storage is used."""
import os
import shutil
from pathlib import Path

import pytest

from src.services.cloud_storage import factory
from src.services.cloud_storage.local_storage import LocalStorageService
from src.utils import secret_box
from src.utils.settings import Settings, get_settings


@pytest.fixture
def storage(tmp_path):
    return LocalStorageService(tmp_path / "files")


@pytest.fixture
def put(storage, tmp_path):
    def _put(*keys):
        source = tmp_path / "source"
        source.write_bytes(b"data")
        for key in keys:
            assert storage.upload_file(source, key)["success"]

    return _put


@pytest.fixture
def configure(monkeypatch):
    def _configure(mode="auto", project=None, bucket=None):
        monkeypatch.setenv("STORAGE_BACKEND", mode)
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT_ID", project or "")
        monkeypatch.setenv("GOOGLE_CLOUD_BUCKET_NAME", bucket or "")
        get_settings.cache_clear()

    yield _configure
    get_settings.cache_clear()


def test_upload_then_download_keeps_bytes_and_key(storage, tmp_path):
    source = tmp_path / "a.pdf"
    source.write_bytes(b"%PDF-1")
    key = "2026-11/unlocked_statements/axis_1.pdf"

    assert storage.upload_file(source, key, content_type="application/pdf", metadata={"a": "b"})["success"]
    assert storage.file_exists(key)
    assert storage.download_file(key, tmp_path / "out" / "b.pdf")["success"]
    assert (tmp_path / "out" / "b.pdf").read_bytes() == b"%PDF-1"

    temporary = storage.download_to_temp_file(key)
    assert temporary["temp_path"].endswith(".pdf")
    temporary["cleanup"]()
    assert storage.file_exists(key)


def test_listing_is_a_string_prefix_and_sorted(storage, put):
    put("2026-11/x/axis_atlas_1.pdf", "2026-11/x/axis_2.pdf", "2026-11/x/hdfc.pdf")

    expected = ["2026-11/x/axis_2.pdf", "2026-11/x/axis_atlas_1.pdf"]
    assert [f["name"] for f in storage.list_files("2026-11/x/axis_")] == expected
    assert storage.list_names("2026-11/x/axis_") == expected
    assert storage.list_files("2027-01/x/") == []


def test_missing_file(storage, tmp_path):
    assert storage.download_file("nope.csv", tmp_path / "o")["success"] is False
    assert storage.download_to_temp_file("nope.csv")["success"] is False
    assert storage.file_exists("nope.csv") is False


@pytest.mark.parametrize("key", ["../x", "a/../../x", "/etc/hostname", "", ".", "a/.hidden"])
def test_keys_cannot_leave_the_folder(storage, tmp_path, key):
    source = tmp_path / "source"
    source.write_bytes(b"data")

    assert storage.upload_file(source, key)["success"] is False
    assert storage.download_file(key, tmp_path / "out")["success"] is False
    assert storage.file_exists(key) is False
    assert not (tmp_path / "x").exists()
    assert not (tmp_path / "out").exists()


def test_symlink_out_of_the_folder_is_refused(storage, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("s")
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "link").symlink_to(outside)

    assert storage.download_file("link/secret", tmp_path / "out")["success"] is False
    assert storage.upload_file(outside / "secret", "link/new")["success"] is False
    assert not (outside / "new").exists()
    assert storage.list_names() == []


def test_failed_write_leaves_no_partial_file(storage, tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"data")

    def fail(src, dst):
        open(dst, "wb").write(b"da")
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copyfile", fail)

    assert storage.upload_file(source, "a/b.csv")["success"] is False
    assert storage.list_files() == []
    assert list((tmp_path / "files").rglob("*.*")) == []


def test_refuses_to_store_in_a_container_without_a_volume(storage, tmp_path, monkeypatch):
    monkeypatch.setattr(secret_box, "_in_container", lambda: True)
    monkeypatch.setattr(secret_box, "_on_mount", lambda directory: False)
    source = tmp_path / "source"
    source.write_bytes(b"data")

    result = storage.upload_file(source, "a.csv")

    assert result["success"] is False
    assert "volume" in result["error"]
    assert not (tmp_path / "files" / "a.csv").exists()


@pytest.mark.parametrize("mode,project,bucket,expected", [
    ("auto", None, None, "local"),
    ("auto", "  ", "  ", "local"),
    ("auto", "p", "b", "gcs"),
    ("local", "p", "b", "local"),
    ("gcs", "p", "b", "gcs"),
    ("", None, None, "local"),
])
def test_backend_choice(configure, mode, project, bucket, expected):
    configure(mode, project, bucket)
    assert factory.storage_backend() == expected


@pytest.mark.parametrize("mode,project,bucket", [
    ("auto", "p", None),
    ("auto", None, "b"),
    ("gcs", None, None),
    ("s3", None, None),
])
def test_bad_configuration_is_refused(configure, mode, project, bucket):
    configure(mode, project, bucket)
    with pytest.raises(factory.StorageConfigError):
        factory.storage_backend()


def test_local_backend_lives_under_the_data_directory(configure, monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    configure()

    service = factory.get_storage()

    assert isinstance(service, LocalStorageService)
    assert service.root == tmp_path / "files"


async def test_source_pdf_is_served_from_local_disk(configure, monkeypatch, tmp_path, scratch_db):
    from src.apis.routes import transaction_read_routes as routes

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    configure()
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-local")
    key = "2026-11/unlocked_statements/axis_20261103.pdf"
    assert factory.get_storage().upload_file(source, key)["success"]

    async def get_transaction(_id):
        return {"account": "Mine", "transaction_date": "2026-11-05",
                "source_file": "axis_20261103.csv"}

    monkeypatch.setattr(routes.TransactionOperations, "get_transaction_by_id", get_transaction)
    response = await routes.get_transaction_source_pdf("t1")

    with open(response.path, "rb") as served:
        assert served.read() == b"%PDF-local"


@pytest.mark.parametrize("committed", ["configs/.env", ".env.example", "../.env.example"])
def test_committed_config_points_at_no_bucket(monkeypatch, committed):
    for name in ("STORAGE_BACKEND", "GOOGLE_CLOUD_PROJECT_ID", "GOOGLE_CLOUD_BUCKET_NAME"):
        monkeypatch.delenv(name, raising=False)
    path = Path(__file__).resolve().parents[1] / committed
    assert path.is_file()

    settings = Settings(_env_file=str(path))

    assert not settings.GOOGLE_CLOUD_PROJECT_ID
    assert not settings.GOOGLE_CLOUD_BUCKET_NAME


def test_a_stored_file_is_on_disk_before_it_takes_its_name(storage, tmp_path, monkeypatch):
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd)))
    monkeypatch.setattr(os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b)))
    source = tmp_path / "source"
    source.write_bytes(b"data")

    assert storage.upload_file(source, "a/b.csv")["success"]

    assert events.index("fsync") < events.index("replace") < len(events) - 1
    assert events[-1] == "fsync"
