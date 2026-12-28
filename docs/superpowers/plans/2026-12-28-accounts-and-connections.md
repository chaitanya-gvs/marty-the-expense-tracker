# Accounts and Connections Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Create and edit accounts from the UI, connect Gmail from the UI, encrypt stored secrets, and stop using the account nickname to decide how an account is processed.

**Architecture:** Each account gets an immutable `slug` (used in filenames) and a nullable `parser_key` (which built-in parser handles it); all dispatch goes through those two columns. Secrets are Fernet-encrypted with a key kept in a data volume. Gmail credentials come from an in-process store that reads the database first and `.env` second.

**Tech Stack:** FastAPI, SQLAlchemy async, Alembic, Postgres 16, `cryptography`, `google-auth-oauthlib` 1.3.x, Next.js 15, TanStack Query.

**Spec:** `docs/superpowers/specs/2026-12-28-pluggable-extraction-and-onboarding-design.md`

**Not in this plan:** a new bank still cannot be extracted. An account created here has no `parser_key` until the spec engine (step 4), and the UI says so.

## Global Constraints

- **Work in a git worktree, never in the live checkout.** `marty-backend` on this machine bind-mounts `backend/src` and `main.py` from it; a container restart would run half-finished code and migrate the real database.
- **Never run tests or migrations against the live database.** Every `pytest` and `alembic` command is prefixed with `DB_HOST=localhost DB_PORT=55432 DB_NAME=marty_test DB_USER=postgres DB_PASSWORD=test` (set `T="<those assignments>"`, then run `env $T poetry run pytest`).
- Backend commands run from `backend/`, frontend commands from `frontend/`.
- `.env` credentials keep working; the maintainer's install must work after upgrade with no new setup.
- Existing banks keep their parsers, schemas and standardizers.
- Gmail scope is exactly `https://www.googleapis.com/auth/gmail.readonly`.
- Secrets are never returned by any API and never logged.
- One install serves one user or household; the backend runs one uvicorn worker.

## Review Focus

- The key file is missing or different while encrypted values exist: startup fails with a clear message and no new key is generated. (Task 1)
- A `.env` refresh token is used with the OAuth client saved in the UI: it must keep using the `.env`/file client. (Task 6)
- An account with no `parser_key` must not be searched for statements or widen the search window. (Task 3)
- Renaming an account keeps its history attached. (Task 4)
- A stale or reused OAuth state, or a pasted URL carrying `error=access_denied`: a plain error, nothing saved. (Task 7)

---

### Task 1: Test database and secret box

**Files:**
- Create: `backend/src/utils/secret_box.py`, `backend/tests/conftest.py`, `backend/tests/test_secret_box.py`
- Modify: `backend/src/utils/settings.py`, `backend/pyproject.toml`, `backend/poetry.lock`, `backend/Dockerfile`, `docker-compose.yml`

**Interfaces — Produces:**
- `Settings.DATA_DIR: str` (default `<backend>/data`), `Settings.MARTY_SECRET_KEY: str | None`
- `secret_box.encrypt(plain: str) -> str` returns `"enc:v1:<token>"`; `decrypt(value: str) -> str` returns unprefixed values unchanged; `is_encrypted(value: str) -> bool`
- `secret_box.ensure_key(has_ciphertext: bool) -> None`, raising `SecretKeyError`
- pytest fixture `scratch_db`: fresh schema from `Base.metadata.create_all`, dropped afterwards; skips unless `DB_PORT=55432` and `DB_NAME=marty_test`; resets the cached engine in `connection.py` and `get_settings.cache_clear()`

- [ ] **Step 1: Start the scratch database and record the baseline**

```bash
docker run -d --name marty-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=marty_test -p 55432:5432 postgres:16-alpine
```
Run `env $T poetry run pytest tests/ -q` and save the failing test names. Later tasks must add no new failures.

- [ ] **Step 2: Write the failing tests** (each points `DATA_DIR` at `tmp_path`)

```python
def test_round_trip_is_prefixed_and_hides_plaintext():
    token = encrypt("hunter2")
    assert token.startswith("enc:v1:") and "hunter2" not in token
    assert decrypt(token) == "hunter2"

def test_legacy_plaintext_passes_through():
    assert decrypt("hunter2") == "hunter2"

def test_key_file_created_private(tmp_path):
    encrypt("x")
    assert (tmp_path / "master.key").stat().st_mode & 0o777 == 0o600

def test_missing_key_with_ciphertext_refuses(tmp_path):
    with pytest.raises(SecretKeyError):
        ensure_key(has_ciphertext=True)
    assert not (tmp_path / "master.key").exists()

def test_wrong_key_raises_secret_key_error():
    ...  # encrypt, replace master.key with Fernet.generate_key(), assert decrypt raises SecretKeyError
```

- [ ] **Step 3: Run** `env $T poetry run pytest tests/test_secret_box.py -v` — expected FAIL (module missing).
- [ ] **Step 4: Implement.** `MARTY_SECRET_KEY` wins over `DATA_DIR/master.key`. Create the file with `os.open(..., O_EXCL, 0o600)`, only from `encrypt` or `ensure_key(False)`; `decrypt` with no key raises `SecretKeyError`. Add `cryptography` to `pyproject.toml` and run `poetry lock`.
- [ ] **Step 5: Persist the key in Docker.** In `Dockerfile`, `mkdir -p /app/data && chown -R appuser:appgroup /app/data` before `USER appuser`. In `docker-compose.yml`, add named volume `marty_data` mounted at `/app/data` on `backend` (the prod override merges it).
- [ ] **Step 6: Run the tests** — expected PASS. Commit `feat: encrypted secret box and scratch test database`.

### Task 2: Account columns and encrypted statement passwords

**Files:**
- Create: `backend/src/services/database_manager/migrations/versions/p1q2r3s4t5u6_add_account_slug_parser_key.py` (down_revision `o0p1q2r3s4t5`), `backend/src/services/accounts/__init__.py`, `backend/src/services/accounts/keys.py`, `backend/scripts/decrypt_statement_passwords.py`, `backend/tests/test_account_keys.py`
- Modify: `models/account.py`, `operations/account_operations.py`, `utils/password_manager.py`, `main.py`

**Interfaces — Produces:**
- Columns: `slug: str` (not null, unique), `parser_key: str | None`, `statement_match: str | None`
- `keys.PARSER_KEYS`: `amazon_pay_icici, axis_atlas, axis_bank_savings, cashback_sbi, sbi_savings, swiggy_hdfc, yes_bank_savings`
- `keys.ALERT_PARSER_KEYS`: all of those except `sbi_savings`
- `keys.make_slug(nickname: str, taken: set[str]) -> str`
- `keys.parser_key_for_existing(nickname: str) -> str | None`
- `AccountOperations.get_account_by_slug(slug) -> dict | None` (includes inactive), `encrypt_plaintext_passwords() -> int`

- [ ] **Step 1: Write the failing tests.** Slugs must equal today's filename prefixes or existing files and log rows are orphaned.

```python
@pytest.mark.parametrize("nickname,slug", [
    ("SBI Savings Account", "sbi_savings"), ("Cashback SBI Credit Card", "cashback_sbi"),
    ("Yes Bank Savings Account", "yes_bank_savings"), ("Amazon Pay ICICI Credit Card", "amazon_pay_icici"),
    ("Axis Atlas Credit Card", "axis_atlas"), ("Axis Bank Savings Account", "axis_bank_savings"),
    ("Swiggy HDFC Credit Card", "swiggy_hdfc"),
])
def test_existing_nicknames_keep_their_keys(nickname, slug):
    assert make_slug(nickname, set()) == slug
    assert parser_key_for_existing(nickname) == slug

def test_bare_sbi_alias():
    assert parser_key_for_existing("SBI") == "sbi_savings"

def test_new_bank_has_no_parser_and_collisions_suffix():
    assert parser_key_for_existing("Axis Neo Credit Card") is None
    assert make_slug("Axis Atlas Credit Card", {"axis_atlas"}) == "axis_atlas_2"
    assert make_slug("A/B  Card!", set()) == "a_b_card"
```
Plus a `scratch_db` test: an account inserted with plaintext password is encrypted by `encrypt_plaintext_passwords()`, a second call returns `0`, and `BankPasswordManager.get_password_for_sender_async` returns the plaintext.

- [ ] **Step 2: Run** them — expected FAIL.
- [ ] **Step 3: Implement.** The migration adds the columns, backfills `slug` and `parser_key` with the functions above (null nickname → slug from `bank_name`), then sets `slug` not null and unique. In `main.py` lifespan, call `ensure_key(has_ciphertext=...)` then `encrypt_plaintext_passwords()`. The password manager decrypts. The script reverses encryption, for rolling back to old code.
- [ ] **Step 4: Check the migration on a copy of the old schema.** Create the schema from the `main` branch models, `alembic stamp o0p1q2r3s4t5`, insert two rows, `env $T poetry run alembic upgrade head`; expected: both rows have `slug`. Also run `downgrade -1` and `upgrade head` again.
- [ ] **Step 5: Run tests** — PASS. Commit `feat: account slug and parser key; encrypt statement passwords`.

### Task 3: Dispatch by slug and parser key

**Files:**
- Create: `backend/src/services/accounts/resolver.py`, `backend/tests/test_account_dispatch.py`
- Modify: `orchestrator/statement_workflow.py`, `orchestrator/statement_extractor_helper.py`, `orchestrator/transaction_standardizer.py`, `orchestrator/csv_processor.py`, `statement_processor/document_extractor.py`, `statement_processor/pdf_unlocker.py`, `email_ingestion/alert_ingestion_service.py`, `email_ingestion/parsers/__init__.py`, `operations/account_operations.py`, `operations/statement_log_operations.py`, `scripts/{smoke_test_extraction,validate_extraction,validate_email_dedup}.py`, affected tests

**Interfaces:**
- Consumes: Task 2 columns, `get_account_by_slug`
- Produces:
  - `resolve_statement_account(accounts: list[dict], sender: str, subject: str, filename: str) -> dict` raising `NoAccountError` or `AmbiguousAccountError`
  - `DocumentExtractor.extract_from_pdf(pdf_path, parser_key: str, account_slug: str, save_results=True, email_date=None)`
  - `PDFUnlocker.unlock_pdf_with_password(pdf_path, password, account_slug: str | None = None)`
  - `TransactionStandardizer.process_csv_file(csv_path: Path, parser_key: str)`
  - `parser_registry.get_parser(parser_key: str) -> BaseAlertParser | None` (replaces `get_parser_for_account`)
  - `StatementLogOperations.check_accounts_complete(account_ids: list[str], statement_month: str) -> bool`

- [ ] **Step 1: Write the failing tests**

```python
def test_single_account_for_sender_needs_no_match():
    assert resolve_statement_account([card_a], "cc@bank.in", "any", "s.pdf") is card_a

def test_shared_sender_uses_statement_match_case_insensitively():
    # card_a.statement_match="1234", card_b.statement_match="Neo"
    assert resolve_statement_account([card_a, card_b], "cc@bank.in", "Your NEO statement", "s.pdf") is card_b

def test_shared_sender_without_unique_match_raises():
    with pytest.raises(AmbiguousAccountError):
        resolve_statement_account([card_a, card_b], "cc@bank.in", "Statement", "s.pdf")

async def test_account_without_parser_is_not_searched(scratch_db):
    # one processed account with parser_key, one new account without
    assert await AccountOperations.get_all_statement_senders() == ["old@bank.in"]
    assert (await AccountOperations.get_statement_account_date_stats())["null_count"] == 0

async def test_new_axis_card_is_not_processed_as_atlas(scratch_db):
    # account slug "axis_neo", parser_key None
    df = await standardizer.process_with_dynamic_method(atlas_df, "axis_neo", "axis_neo_20261201.csv")
    assert df.empty

async def test_one_finished_card_does_not_finish_the_sender(scratch_db):
    assert await StatementLogOperations.check_accounts_complete([id_a, id_b], "2026-11") is False

async def test_alert_account_without_parser_is_not_an_error(scratch_db):
    result = await AlertIngestionService().run()
    assert result["errors"] == 0 and result["processed"] == 0
```

- [ ] **Step 2: Run** them — expected FAIL.
- [ ] **Step 3: Statements.** `get_all_statement_senders` and `get_statement_account_date_stats` add `parser_key IS NOT NULL`. In `_download_statements_from_sender`, resolve the account per email and carry `account_id`, `account_slug`, `account_nickname`, `parser_key` in `statement_data`; unlock, extraction, filenames and the last-statement-date update read from it, never from a second sender lookup. An ambiguous email emits a warning naming both accounts and is skipped. Paths that only have a filename use its slug with `get_account_by_slug`. Keep the sender-based completeness check for single-account senders (old log rows may lack `account_id`).
- [ ] **Step 4: Standardizer, extractor, unlocker.** Method is `process_<parser_key>`; unknown slug or null key returns an empty frame and logs an error. Delete `get_processing_method`'s nickname munging, `get_account_nickname_by_pattern`, `_map_nickname_to_schema`, `_get_schema_key`, `_get_sender_email_from_filename` and the substring chain in `process_csv_file`.
- [ ] **Step 5: Alerts.** Use `get_parser(account["parser_key"])`; no parser → skip the account with an info event. Remove the sender-keyed registry.
- [ ] **Step 6: Run** the full suite — no new failures, new tests PASS. Then `grep -rnE "get_account_nickname_by_(pattern|sender)|get_parser_for_account|_map_nickname" src scripts tests` — expected: no output.
- [ ] **Step 7: Commit** `refactor: dispatch accounts by slug and parser key`.

### Task 4: Account API

**Files:**
- Create: `backend/src/apis/routes/account_routes.py`, `backend/src/apis/schemas/accounts.py`, `backend/tests/test_account_routes.py`
- Modify: `main.py`, `operations/account_operations.py`

**Interfaces — Produces** (all under `/api/accounts`, authenticated):
- `GET ?include_inactive=bool` → `list[AccountOut]`
- `POST` (`AccountCreate`) → `201 AccountOut`; `PATCH /{id}` (`AccountUpdate`, all optional) → `AccountOut`; `DELETE /{id}` → `204` (sets `is_active=false`)
- `GET /parser-keys` → `list[{key, has_alert_parser}]`
- `AccountCreate`: `nickname, bank_name, account_type ("credit_card"|"savings"|"current"), account_number, statement_sender, statement_password` (required, min length 1); `alert_sender, statement_match, parser_key, billing_cycle_start (1–31)` optional
- `AccountOut`: the same minus `statement_password`, plus `id, slug, is_active, has_password, last_statement_date`

- [ ] **Step 1: Write the failing tests** (`scratch_db`, override `get_current_user`)
  - `test_create_returns_no_password`: 201; `"statement_password" not in body`; `has_password is True`; stored value starts `enc:v1:`
  - `test_nickname_unique_case_insensitively` → 409; `test_nickname_splitwise_reserved` → 422
  - `test_shared_sender_requires_distinct_statement_match`: second account on a sender → 409 unless both have different non-empty `statement_match`
  - `test_unknown_parser_key_rejected` → 422
  - `test_rename_keeps_history`: after `PATCH nickname`, `transactions.account`, `review_queue.account` and `statement_processing_log.account_nickname` all hold the new name; `slug` unchanged
  - `test_patch_without_password_keeps_it`
  - `test_delete_deactivates`: row remains, absent from default list
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement**; the rename updates all four tables in one transaction. **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat: account create and edit API`.

### Task 5: Frontend Accounts tab

**Files:**
- Create: `frontend/src/components/settings/accounts-manager.tsx`, `frontend/src/hooks/use-managed-accounts.ts`
- Modify: `frontend/src/app/settings/page.tsx`, `frontend/src/lib/api/client.ts`, `frontend/src/lib/types/index.ts`

**Interfaces:**
- Consumes: Task 4 routes
- Produces: `ManagedAccount` type mirroring `AccountOut`; `apiClient.getManagedAccounts/createAccount/updateAccount/deactivateAccount/getParserKeys`; query key `["managed-accounts"]`; `?tab=` selects the settings tab

- [ ] **Step 1: Make `client.ts` keep server error text**: on a failed response, throw `detail` from the JSON body when it is a string, else the current message.
- [ ] **Step 2: Build the tab**, following `categories-manager.tsx`: list with deactivate (confirmation dialog), and one create/edit dialog. Password field is write-only; blank on edit means unchanged. Show `statement_match` with help "Only needed if two accounts get statements from the same address". An account with no `parser_key` shows the badge **Extraction not set up yet**.
- [ ] **Step 3: Read the tab from `useSearchParams`** inside `<Suspense>`.
- [ ] **Step 4: Verify** `npm run type-check && npm run lint && npm run build` — no new errors. Then, against a backend on the scratch database, create, rename and deactivate an account and check the duplicate-nickname message appears.
- [ ] **Step 5: Commit** `feat: accounts tab in settings`.

### Task 6: Gmail credential store

**Files:**
- Create: `backend/src/services/email_ingestion/credential_store.py`, `models/app_setting.py`, `models/gmail_connection.py`, migration `q2r3s4t5u6v7_add_gmail_connection.py` (down_revision `p1q2r3s4t5u6`), `backend/tests/test_credential_store.py`
- Modify: `models/__init__.py`, `migrations/env.py`, `scripts/init_db.py`, `main.py`, `email_ingestion/{client,token_manager,auth,service}.py`, `apis/routes/transaction_read_routes.py`, `orchestrator/statement_workflow.py`

**Interfaces — Produces:**
- `app_settings(key text pk, value text)`; `gmail_connections(slot text pk, email text, refresh_token text, status text "connected"|"needs_reconnect", last_error text, updated_at)`; secrets stored via `secret_box`
- `GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]`
- `@dataclass GmailCredentials(slot, client_id, client_secret, refresh_token, source: Literal["app","env"])`
- `credential_store`: `async load()`, `get(slot) -> GmailCredentials | None`, `is_connected(slot) -> bool`, `client_config() -> dict | None`, `async save_client(client_id, client_secret)`, `async save_connection(slot, refresh_token, email)`, `async disconnect(slot)`, `mark_needs_reconnect(slot, error)`

- [ ] **Step 1: Write the failing tests**

```python
async def test_env_token_works_with_nothing_in_db(scratch_db, env_gmail):
    await store.load()
    assert store.get("primary").source == "env"

async def test_env_token_keeps_env_client_after_ui_client_saved(scratch_db, env_gmail):
    await store.save_client("ui-id", "ui-secret")
    assert store.get("primary").client_id == "env-id"

async def test_app_connection_wins_and_is_stored_encrypted(scratch_db, env_gmail):
    await store.save_connection("primary", "rt-app", "a@example.com")
    assert store.get("primary").refresh_token == "rt-app"
    # raw row value starts with "enc:v1:"

async def test_changing_client_flags_app_connections(scratch_db):
    ...  # save_client, save_connection, save_client with a new id → status == "needs_reconnect"

def test_token_manager_requests_readonly_only():
    assert TokenManager()._create_credentials().scopes == GMAIL_SCOPES
```

The `env_gmail` fixture sets `GOOGLE_CLIENT_ID=env-id`, a secret and refresh token, and blanks `GOOGLE_CLIENT_SECRET_FILE` so the real `.env` cannot leak into the test.

- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement.** `env` credentials use the existing env variables and client-secret JSON file. `EmailClient`, `TokenManager` and `EmailAuthHandler` take credentials from the store; delete the `gmail.modify` entries. A `RefreshError` calls `mark_needs_reconnect`. Saving or disconnecting clears `EmailClient._credentials_cache[slot]`. Replace every `settings.GOOGLE_REFRESH_TOKEN_2` check outside the store with `is_connected("secondary")`. Call `load()` in the lifespan and at the start of the scripts that use Gmail. Register the models where `create_all` and Alembic look.
- [ ] **Step 4: Run** the full suite — new tests PASS, no new failures. Commit `feat: gmail credentials from the database with env fallback`.

### Task 7: Gmail connect routes

**Files:**
- Create: `backend/src/apis/routes/gmail_routes.py`, `backend/src/services/email_ingestion/oauth_flow.py`, `backend/tests/test_gmail_routes.py`
- Modify: `main.py`, `utils/settings.py`

**Interfaces:**
- Consumes: Task 6 store
- Produces:
  - `Settings.GMAIL_REDIRECT_URI` (default `http://localhost:8000/api/gmail/callback`)
  - `start_flow(slot) -> str` (auth URL); `async finish_flow(state, code) -> str` (email address)
  - `GET /api/gmail/status` → `{client_configured, redirect_uri, connections: [{slot, connected, email, source, status, error}]}`; it refreshes each token and records failures
  - `PUT /api/gmail/client {client_id, client_secret}` → `204`
  - `POST /api/gmail/connect {slot}` → `{auth_url}`
  - `GET /api/gmail/callback?state&code` (public) → redirect to `FRONTEND_URL/settings?tab=gmail&result=connected|error`
  - `POST /api/gmail/exchange {redirect_url}` → `{email}`
  - `DELETE /api/gmail/connections/{slot}` → `204`

- [ ] **Step 1: Write the failing tests** (mock `google_auth_oauthlib.flow.Flow` and the profile call)
  - `test_connect_without_client_is_400`
  - `test_exchange_uses_the_same_code_verifier_as_connect` — 1.3.x enables PKCE by default, and a second `Flow` without the verifier fails
  - `test_state_is_single_use` and `test_state_expires_after_10_minutes` → 400, nothing saved
  - `test_pasted_url_with_access_denied` → 400 "Google access was not granted"
  - `test_no_refresh_token_is_an_error`
  - `test_callback_needs_no_cookie` and `test_other_gmail_routes_need_auth`
  - `test_status_never_contains_secrets`
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement.** Pending flows are an in-memory dict `state -> (slot, code_verifier, expires_at)`. Authorization uses `access_type="offline"`, `prompt="consent"`, no `include_granted_scopes`. Read the address with `users().getProfile(userId="me")`. Mount the callback on a separate router without the auth dependency.
- [ ] **Step 4: Run** — PASS. Commit `feat: connect gmail from the app`.

### Task 8: Frontend Gmail tab and setup notes

**Files:**
- Create: `frontend/src/components/settings/gmail-connection.tsx`, `frontend/src/hooks/use-gmail-connection.ts`, `docs/gmail-setup.md`
- Modify: `frontend/src/app/settings/page.tsx`, `frontend/src/lib/api/client.ts`, `frontend/src/lib/types/index.ts`, `README.md`, `.env.example`

**Interfaces — Consumes:** Task 7 routes, Task 5 `?tab=` handling.

- [ ] **Step 1: Build the tab:** client ID and secret form showing the redirect URI to register; Connect / Reconnect / Disconnect per slot; a warning when `status == "needs_reconnect"`; "Configured in .env" when `source == "env"`; and, when the redirect URI is on localhost but the page is not, a field "Paste the address your browser ended up on" posting to `/exchange`.
- [ ] **Step 2: Write `docs/gmail-setup.md`:** create a Google Cloud project, enable the Gmail API, set the consent screen to **In production** (Testing expires tokens after 7 days), add the `gmail.readonly` scope, create a *Web application* client with the redirect URI shown in the app. Document `MARTY_SECRET_KEY` and `GMAIL_REDIRECT_URI`, and that losing `master.key` means re-entering every secret.
- [ ] **Step 3: Verify** `npm run type-check && npm run lint && npm run build`. With a real OAuth client and the scratch database, connect through the redirect and through the paste field.
- [ ] **Step 4: Commit** `feat: gmail tab and setup guide`.

## Before going live on the maintainer's install

1. Back up the database.
2. Rebuild the backend image (new volume and directory) rather than only restarting.
3. After first start, copy `master.key` out of the `marty_data` volume and keep it with the backups.
4. Check that the Gmail tab shows the `.env` connection and that one statement run completes.
