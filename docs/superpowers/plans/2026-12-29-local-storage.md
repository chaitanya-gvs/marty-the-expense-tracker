# Local Storage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A new install keeps statements and CSVs on its own disk, with no Google Cloud setup. A configured bucket keeps being used.

**Architecture:** A `LocalStorageService` offers the methods callers already use on `GoogleCloudStorageService`, with the same keys. A factory picks one from settings, and every caller goes through it.

**Tech Stack:** FastAPI, pydantic-settings, pytest, Docker Compose.

**Spec:** `docs/superpowers/specs/2026-12-29-local-storage-and-app-passwords-design.md` (Part 1 only).

## Global Constraints

- `STORAGE_BACKEND` is `auto` (default), `local` or `gcs`. `auto` is `gcs` when `GOOGLE_CLOUD_PROJECT_ID` and `GOOGLE_CLOUD_BUCKET_NAME` are both set, `local` when neither is. Exactly one set, or `gcs` without both, is an error at startup. Empty or blank values are unset.
- Local files live in `DATA_DIR/files`. Keys are identical across backends.
- The maintainer's deploy command (`docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build`) stays unchanged.
- Never run tests or migrations against the live database. Use a throwaway Postgres: `DB_HOST=localhost DB_PORT=55432 DB_NAME=marty_test DB_USER=postgres DB_PASSWORD=test GOOGLE_REFRESH_TOKEN=dummy GOOGLE_CLIENT_ID=dummy GOOGLE_CLIENT_SECRET=dummy`.
- Do not start, stop or rebuild the live `marty-*` containers.
- The repository is public: no real names, account details or bucket names in code, tests or commits.
- Before Task 1, run the suite once and save the list of failures as the baseline. No new failures.

## Review Focus

1. A key containing `..`, an absolute path, or a symlink leading outside the folder: refused, nothing written or read.
2. A bucket half configured, or passed by compose as empty strings: error for half, local for empty.
3. Listing `2026-11/unlocked_statements/axis_` when the folder does not exist, or holds `axis_atlas_…` and temporary files: empty list, or exactly the string-prefix matches.
4. A container whose data folder is not a volume: refuse to store, rather than lose files on the next rebuild.
5. A fresh clone with no `backend/configs/secrets/` folder, and an existing install with a full one: production compose config is valid for both.

---

### Task 1: Local backend and factory

**Files:**
- Create: `backend/src/services/cloud_storage/local_storage.py`, `backend/src/services/cloud_storage/factory.py`
- Modify: `backend/src/utils/settings.py` (add `STORAGE_BACKEND: str = "auto"`), `backend/src/services/cloud_storage/gcs_service.py` (add `list_names`), `backend/src/utils/secret_box.py` (make `_in_container` and `_on_mount` importable), `backend/main.py` (resolve and log the backend at startup)
- Test: `backend/tests/test_local_storage.py`

**Interfaces:**
- Produces: `factory.storage_backend() -> Literal["local", "gcs"]` (raises `StorageConfigError`), `factory.get_storage() -> LocalStorageService | GoogleCloudStorageService`, `factory.StorageConfigError(ValueError)`.
- `LocalStorageService(root: Path | None = None)`; `root` defaults to `Path(settings.DATA_DIR) / "files"`. Methods, with the signatures and result dicts of `GoogleCloudStorageService`: `upload_file`, `download_file`, `download_to_temp_file`, `list_files`, `file_exists`. `content_type` and `metadata` are accepted and ignored.
- Both services: `list_names(prefix: str = "") -> list[str]`, sorted, raising on errors (unlike `list_files`, which returns `[]`).

- [ ] **Step 1: Write the failing tests**

```python
def test_upload_then_download_keeps_bytes_and_key(storage, tmp_path):
    src = tmp_path / "a.pdf"; src.write_bytes(b"%PDF-1")
    assert storage.upload_file(src, "2026-11/unlocked_statements/axis_1.pdf")["success"]
    out = tmp_path / "out" / "b.pdf"
    assert storage.download_file("2026-11/unlocked_statements/axis_1.pdf", out)["success"]
    assert out.read_bytes() == b"%PDF-1"

def test_listing_is_a_string_prefix_and_sorted(storage, put):
    put("2026-11/x/axis_atlas_1.pdf", "2026-11/x/axis_2.pdf", "2026-11/x/hdfc.pdf")
    assert [f["name"] for f in storage.list_files("2026-11/x/axis_")] == [
        "2026-11/x/axis_2.pdf", "2026-11/x/axis_atlas_1.pdf"]
    assert storage.list_files("2027-01/x/") == []

def test_missing_file(storage, tmp_path):
    assert storage.download_file("nope.csv", tmp_path / "o")["success"] is False
    assert storage.file_exists("nope.csv") is False

@pytest.mark.parametrize("key", ["../x", "a/../../x", "/etc/passwd", ""])
def test_keys_cannot_leave_the_folder(storage, tmp_path, key): ...  # upload and download both fail, nothing created outside root

def test_symlink_out_of_the_folder_is_refused(storage, tmp_path): ...
def test_failed_write_leaves_no_partial_file(storage, monkeypatch): ...  # copy raises; key absent from list_files
def test_refuses_to_store_in_a_container_without_a_volume(monkeypatch, storage, tmp_path): ...  # success False, error names the volume

@pytest.mark.parametrize("mode,project,bucket,expected", [
    ("auto", None, None, "local"), ("auto", "", "  ", "local"),
    ("auto", "p", "b", "gcs"), ("local", "p", "b", "local"), ("gcs", "p", "b", "gcs")])
def test_backend_choice(mode, project, bucket, expected): ...

@pytest.mark.parametrize("mode,project,bucket", [
    ("auto", "p", None), ("auto", None, "b"), ("gcs", None, None), ("s3", None, None)])
def test_bad_configuration_is_refused(mode, project, bucket): ...  # StorageConfigError
```

- [ ] **Step 2: Run** `poetry run pytest tests/test_local_storage.py -v` — expected: import errors.
- [ ] **Step 3: Implement.** Writes go to a `.`-prefixed temporary file in the target folder, then `os.replace`. Listing skips names starting with `.`. In `main.py`, call `storage_backend()` where startup loads credentials, so a bad configuration stops the server, and log the result.
- [ ] **Step 4: Run** the same command — expected: all pass.
- [ ] **Step 5: Commit** `feat(storage): local backend and backend choice`

### Task 2: Route every caller through the factory

**Files:**
- Modify: `statement_workflow.py`, `held.py`, `transaction_read_routes.py` (under `backend/src/`); `scripts/replay_reconciliation.py`, `smoke_test_extraction.py`, `test_page_filter.py`, `validate_extraction.py`; `frontend/src/lib/workflow-tasks.ts`, `frontend/src/components/workflow/workflow-sheet.tsx`
- Test: the tests that patch `GoogleCloudStorageService` (`grep -rn GoogleCloudStorageService backend/tests`), plus one new end-to-end test in `test_local_storage.py`

**Interfaces:**
- Consumes: `get_storage()`, `list_names()`.

- [ ] **Step 1: Failing test** `test_source_pdf_is_served_from_local_disk`: with `STORAGE_BACKEND=local` and `DATA_DIR=tmp_path`, a PDF stored under `2026-11/unlocked_statements/` is returned by the source PDF route (reuse the fixtures of `test_source_pdf.py`).
- [ ] **Step 2: Run it** — expected: fails building the GCS client.
- [ ] **Step 3: Replace** each `GoogleCloudStorageService()` outside `cloud_storage/` with `get_storage()` and repoint the test patches. `replay_reconciliation.py` uses `list_names` in place of `client.list_blobs`.
- [ ] **Step 4: Wording a user sees** says "storage": progress messages and the preview error in the backend, `"Upload to storage"` and `"Bypass saved-file checks and re-extract"` in the frontend. Event names, function names and log keys stay.
- [ ] **Step 5: Verify** `poetry run pytest tests/` (no failures outside the baseline), `poetry run ruff check` on changed files, `npx tsc --noEmit` and `npm run lint` in `frontend/` (no errors). `grep -rn "GoogleCloudStorageService()" backend/src backend/scripts` finds only the factory.
- [ ] **Step 6: Commit** `feat(storage): use the configured backend everywhere`

### Task 3: Deploy setup, backups and docs

**Files:**
- Modify: `docker-compose.yml`, `docker-compose.prod.yml`, `.env.example`, `Makefile`, `.gitignore`, `README.md`, `docs/models-setup.md`, `scripts/server-setup.sh`
- Create: `docs/storage-setup.md`

- [ ] **Step 1: Compose.** Both files pass `STORAGE_BACKEND` without `=`. In production, replace the three file mounts with `./backend/configs/secrets:/run/marty-secrets:ro` and set `GOOGLE_APPLICATION_CREDENTIALS=/run/marty-secrets/gcs_service_account_key.json`, `GOOGLE_CLIENT_SECRET_FILE=/run/marty-secrets/client_secret.json`, `GOOGLE_CLIENT_SECRET_FILE_2=/run/marty-secrets/client_secret_2.json`. Give the Google variables `:-` defaults.
- [ ] **Step 2: `.env.example`** leaves project ID and bucket name empty and documents `STORAGE_BACKEND`.
- [ ] **Step 3: Backups.** `make backup-files` writes `backups/files-<timestamp>.tar.gz` (mode 0600) from `/app/data/files` through `docker compose exec -T backend`, prints a note and succeeds when there is no such folder, and never includes `master.key`. A failed `tar` leaves no archive. `make backup` runs it after the database backup. Ignore `backups/`.
- [ ] **Step 4: Docs.** `docs/storage-setup.md`: where files are, how to choose, backing up and restoring, that switching backends moves nothing. Update the README and the two scripts' and docs' mentions of required Google Cloud.
- [ ] **Step 5: Verify** in a copy of the repo with no `.env` values for Google and no `backend/configs/secrets/`: `docker compose -f docker-compose.yml -f docker-compose.prod.yml config` succeeds. Build the backend image and run it under a separate project name against a throwaway Postgres with a volume on `/app/data`, no published public ports: the log names the `local` backend. Remove those containers, volumes and images afterwards.
- [ ] **Step 6: Commit** `feat(deploy): run without Google Cloud storage`
