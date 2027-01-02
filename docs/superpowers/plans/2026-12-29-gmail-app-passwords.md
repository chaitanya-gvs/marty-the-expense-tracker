# Gmail App Passwords Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A new user connects Gmail with an email address and app password, without a Google Cloud project; Google sign-in keeps working as before.

**Architecture:** `EmailClient` keeps all parsing and query building, and reaches the mailbox only through a few transport methods. `ImapEmailClient` subclasses it and implements those over IMAP, turning each MIME message into the Gmail API's payload shape, so parsers and routes do not change. `open_mail_client(slot)` picks the class from how the slot is connected.

**Tech Stack:** Python `imaplib` and `email` (no new dependency), Gmail IMAP extensions, SQLAlchemy/Alembic, FastAPI, Next.js.

**Spec:** `docs/superpowers/specs/2026-12-29-local-storage-and-app-passwords-design.md`, Part 2.

## Global Constraints

- The app password is encrypted with `secret_box`, never returned by any API, never logged, never put in an exception message.
- Nothing in a mailbox changes: `EXAMINE` only, `BODY.PEEK[]` only; no `SELECT`, `STORE`, `COPY`, `MOVE`, `APPEND`, `EXPUNGE`.
- Message and thread IDs are `X-GM-MSGID` / `X-GM-THRID` written as lowercase hex, the same strings the API returns.
- One method per slot. Saving one replaces the other. An existing Google sign-in is untouched unless the user replaces it.
- A rejected password marks the connection `needs_reconnect`. A network or server error does not.
- A failed listing raises.
- Google OAuth scope stays exactly `https://www.googleapis.com/auth/gmail.readonly`; `.env` credentials keep working; one uvicorn worker.
- The repository is public: tests and docs use `example.com` addresses and made-up passwords; no personal or cloud identifiers.
- Never run tests or migrations against the live database. Backend commands run from `backend/` with:
  `DB_HOST=localhost DB_PORT=55432 DB_NAME=marty_test DB_USER=postgres DB_PASSWORD=test GOOGLE_REFRESH_TOKEN=dummy GOOGLE_CLIENT_ID=dummy GOOGLE_CLIENT_SECRET=dummy` (written `$SCRATCH` below), against
  `docker run -d --name marty-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=marty_test -p 127.0.0.1:55432:5432 postgres:16-alpine`.
- Before Task 1, record the baseline: `$SCRATCH poetry run pytest -q` (27 known failures on main). No new failures at any task's end.

## Review Focus

1. A connection that drops in the middle of a long run (Gmail closes idle IMAP sessions) — the reader reconnects once and carries on; if it still fails, the last-processed time does not move. (Tasks 1, 3)
2. A password pasted as Google shows it, four groups with ordinary or non-breaking spaces — accepted. (Task 5)
3. A mailbox with a non-English interface, or with All Mail hidden from IMAP — found by flag; if hidden, a message that says which Gmail setting to change. (Task 3)
4. Mail in other character sets, and non-ASCII search words and file names — same text as the API reader, no crash. (Tasks 3, 4)
5. A stored email that has since been trashed or marked as spam — still opens, as it does today. (Task 3)

## File Structure

All paths under `backend/src/services/email_ingestion/` unless given.

- `client.py` (modify): transport methods split out; parsing untouched.
- `errors.py` (new): the three mail errors.
- `imap_session.py` (new): one IMAP connection: login, folders, search, fetch.
- `mime_payload.py` (new): MIME message → Gmail API payload dict.
- `imap_client.py` (new): `ImapEmailClient`.
- `factory.py` (new): `open_mail_client`.
- `credential_store.py`, `models/gmail_connection.py`, a migration, `gmail_routes.py`, `schemas/gmail.py` (modify).
- `frontend/src/components/settings/gmail-connection.tsx` (modify), `gmail-app-password-form.tsx` (new).
- `backend/scripts/compare_mail_readers.py` (new), `docs/gmail-setup.md`, `README.md`.

---

### Task 1: Separate the mailbox transport in `EmailClient`

**Files:**
- Create: `errors.py`, `backend/tests/test_email_client_transport.py`
- Modify: `client.py`, `alert_ingestion_service.py`, `backend/src/services/orchestrator/statement_workflow.py` (`_refresh_all_tokens`)

**Interfaces — Produces:**

```python
# errors.py
class MailError(Exception): ...
class MailAuthError(MailError): ...       # the server rejected the sign-in
class MailUnavailable(MailError): ...     # network or server trouble; try later
class MessageNotFound(MailError): ...

# EmailClient: the only methods that touch the mailbox
def ensure_ready(self) -> bool                                     # replaces _refresh_credentials
def _list_ids(self, query: str, max_results: int) -> list[dict]    # [{"id", "threadId"}], newest first
def _get_message(self, message_id: str, format: str = "full") -> dict   # API message resource
def _get_attachment(self, message_id: str, attachment_id: str) -> bytes
def _get_thread(self, thread_id: str) -> dict                      # {"id", "messages": [...]}
```

- [ ] **Step 1: Write failing tests** using an `EmailClient` subclass that skips `__init__` and overrides the five methods:
  - `test_public_methods_use_only_the_transport`: each of `list_recent_transaction_emails`, `list_recent_alert_emails`, `get_email_content`, `download_attachment`, `search_emails_by_date_range`, `search_emails_for_transaction`, `get_email_thread` returns what the fake transport supplies, with `self.service` unset.
  - `test_failed_alert_listing_raises`: `_list_ids` raises `MailUnavailable` → `list_recent_alert_emails` raises it.
  - `test_unreadable_mail_does_not_move_the_last_processed_time`: `get_email_content` raises `MailUnavailable` for one message → `AlertIngestionService._run_for_account` returns `errors == 1` and `update_alert_last_processed_at` is not awaited.
- [ ] **Step 2:** `$SCRATCH poetry run pytest tests/test_email_client_transport.py -q` — Expected: FAIL (`ensure_ready` / `_list_ids` missing).
- [ ] **Step 3:** Move the `self.service` calls into the five methods, keeping the API paging in `_list_ids`. `list_recent_alert_emails` no longer returns `[]` on error. In `_run_for_account`, skip the watermark update when any fetch raised `MailUnavailable`. `_refresh_all_tokens` calls `self.email_clients[account_id].ensure_ready()` instead of building a `TokenManager` and a service.
- [ ] **Step 4:** Run the new file, then the full suite — Expected: new tests PASS, no new failures.
- [ ] **Step 5:** Commit `refactor(email): separate mailbox access from parsing`.

---

### Task 2: Store app password connections

**Files:**
- Modify: `models/gmail_connection.py`, `credential_store.py`
- Create: `backend/src/services/database_manager/migrations/versions/t5u6v7w8x9y0_add_gmail_app_password.py` (`down_revision = "s4t5u6v7w8x9"`)
- Test: `backend/tests/test_app_password_store.py` (reuse `gmail_env`, `env_gmail` from `tests.test_credential_store`)

**Interfaces — Produces:**

```python
# model: method: str (server default "oauth"; "oauth" | "app_password"),
#        refresh_token: Optional[str], app_password: Optional[str] (encrypted),
# check: the secret matching `method` is set and the other is null.
@dataclass
class AppPasswordCredentials:
    slot: str
    email: str
    password: str = field(repr=False)

ConnectionInfo.method: Literal["oauth", "app_password"]
CredentialStore.get_app_password(slot) -> Optional[AppPasswordCredentials]
async CredentialStore.save_app_password(slot: str, email: str, password: str) -> None
CredentialStore.mark_needs_reconnect / mark_connected: `expected` is (secret, client id or email)
```

- [ ] **Step 1: Write failing tests:**
  - `test_app_password_is_stored_encrypted`: the column starts `enc:v1:`, `get_app_password` returns the plain value, `repr` omits it.
  - `test_app_password_slot_ignores_env_credentials`: with `env_gmail`, after saving, `get("primary") is None` and `is_connected("primary") is True`.
  - `test_saving_one_method_replaces_the_other`: both directions, asserting the other column is NULL.
  - `test_works_without_a_google_client`.
  - `test_disconnect_falls_back_to_env`.
  - `test_saving_a_google_client_leaves_app_passwords_connected`.
  - `test_rejection_of_an_old_password_leaves_the_new_one_connected`.
  - `test_startup_refuses_a_different_key`: only an app password row saved, then `MARTY_SECRET_KEY` changed → `SecretKeyError`.
- [ ] **Step 2:** `$SCRATCH poetry run pytest tests/test_app_password_store.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement.** Add `GmailConnection.app_password` to `encrypted_samples`. `_persist_status` matches whichever stored secret the connection has. `save_client` updates only `method == "oauth"` rows. `save_connection` sets `method="oauth"`, `app_password=None`. The migration's downgrade deletes `app_password` rows before restoring `NOT NULL`.
- [ ] **Step 4:** Run the tests, then `$SCRATCH poetry run alembic upgrade head && $SCRATCH poetry run alembic downgrade -1 && $SCRATCH poetry run alembic upgrade head` on an emptied scratch database — Expected: PASS; all three migrate cleanly.
- [ ] **Step 5:** Commit `feat(gmail): store app password connections`.

---

### Task 3: One IMAP connection

**Files:**
- Create: `imap_session.py`, `backend/tests/fake_imap.py`, `backend/tests/test_imap_session.py`

**Interfaces — Consumes:** `errors.py`. **Produces:**

```python
class ImapSession:
    def __init__(self, email: str, password: str, connect: Callable[[], imaplib.IMAP4] = _connect_gmail)
        # _connect_gmail: IMAP4_SSL("imap.gmail.com", 993, default SSL context, timeout=30)
    def check(self) -> None                                  # sign in and open All Mail
    def search(self, query: str, limit: int) -> list[tuple[str, str]]   # (id, thread id), newest first
    def fetch(self, message_id: str) -> tuple[bytes, str]    # (RFC 822 bytes, thread id)
    def thread_message_ids(self, thread_id: str) -> list[str]           # oldest first
    def close(self) -> None
```

`fake_imap.py`: a threaded plain-TCP server on `127.0.0.1` answering `CAPABILITY, LOGIN, LIST, EXAMINE, UID SEARCH` (including a UTF-8 literal), `UID FETCH, LOGOUT`. It takes folders with their flags, messages with `msgid`/`thrid`, search results per query, can reject the login with a given response line, can drop the connection after N commands, and records every command.

- [ ] **Step 1: Write failing tests:**
  - `test_opens_all_mail_by_flag`: folder `"[Gmail]/Tous les messages"` flagged `\All` is the one examined.
  - `test_hidden_all_mail_says_what_to_change`: no `\All` folder → `MailError` mentioning "Show in IMAP".
  - `test_ids_are_hex_and_newest_first`: msgid `1700000000000000001` → `format(n, "x")`; two hits come back newest first; `limit=1` keeps the newest.
  - `test_query_is_passed_to_gmail_unchanged`: `from:alerts@example.com "₹198"` reaches `X-GM-RAW` as UTF-8, and a query with quotes survives.
  - `test_never_changes_the_mailbox`: after search and fetch, no command is one of the forbidden set and every fetch of a body says `BODY.PEEK[]`.
  - `test_trashed_message_is_still_found`: absent from All Mail, present in the `\Trash` folder; same for `\Junk`. Absent everywhere → `MessageNotFound`.
  - `test_rejected_password`: `NO [AUTHENTICATIONFAILED]` and `NO [ALERT] Application-specific password required` → `MailAuthError`; the message holds no password.
  - `test_server_trouble_is_not_a_rejection`: `NO [UNAVAILABLE]`, "Too many simultaneous connections", refused port, timeout → `MailUnavailable`.
  - `test_reconnects_once_after_a_drop`: dropped mid-session → the call succeeds; dropped twice → `MailUnavailable`.
- [ ] **Step 2:** `poetry run pytest tests/test_imap_session.py -q` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement.** Connect lazily. Guard each operation with a lock. For non-ASCII queries set `conn.literal = query.encode()` and search with `CHARSET UTF-8`. Register `weakref.finalize` so a dropped session logs out. Leave `imaplib` debugging off and never log its command buffer.
- [ ] **Step 4:** Run the tests — Expected: PASS.
- [ ] **Step 5:** Commit `feat(gmail): read a mailbox over IMAP`.

---

### Task 4: The IMAP mail client, used everywhere

**Files:**
- Create: `mime_payload.py`, `imap_client.py`, `factory.py`, `backend/tests/test_imap_client.py`
- Modify: every `EmailClient(account_id=...)` caller: `service.py`, `statement_workflow.py`, `alert_ingestion_service.py`, `transaction_read_routes.py`, `scripts/validate_email_dedup.py`, `scripts/compare_cashback_sbi_statement.py`

**Interfaces — Consumes:** Task 1 transport methods, `get_app_password`, `ImapSession`. **Produces:**

```python
def mime_to_payload(message: email.message.Message) -> dict
    # {"mimeType", "filename", "headers": [{"name","value"}], "body": {...}, "parts": [...]}
def attachment_bytes(message: email.message.Message, attachment_id: str) -> bytes
class ImapEmailClient(EmailClient): def __init__(self, account_id: str = "primary", session: ImapSession | None = None)
def open_mail_client(account_id: str = "primary") -> EmailClient
```

Payload rules: header values are RFC 2047-decoded. A part with a filename has `body = {"attachmentId": <dotted part number>, "size": n}`; any other leaf has `body = {"data": urlsafe base64, "size": n}`, text transcoded to UTF-8 (unknown charset: decode with replacement). A multipart has `body = {"size": 0}` and `parts`. `_get_message(..., "metadata")` also returns `snippet`, the first 200 characters of the body text with whitespace collapsed.

- [ ] **Step 1: Write failing tests** with messages built by `email.message.EmailMessage` and served by `fake_imap`:
  - `test_same_content_as_the_api_reader`: for plain, HTML-only, alternative, mixed-with-PDF and nested samples, `get_email_content` gives the `subject, sender, date, body, attachments` (name, type, size) that `EmailClient` gives for the matching hand-written API payload.
  - `test_charsets_and_encoded_names`: ISO-8859-1 and windows-1252 bodies containing `₹`-free accented text, an unknown charset, an RFC 2047 subject and attachment name.
  - `test_attachment_bytes_match`: `download_attachment` returns the PDF byte for byte.
  - `test_factory_picks_by_method`: app password slot → `ImapEmailClient`; OAuth or `.env` → `EmailClient`; none → `ValueError` as today.
  - `test_rejection_flags_the_slot_and_success_clears_it`: `ensure_ready` returns False and status is `needs_reconnect`; a later success restores `connected`; `MailUnavailable` changes nothing.
  - `test_statement_workflow_prepares_an_app_password_slot`: `_refresh_all_tokens` returns True with an `ImapEmailClient`.
- [ ] **Step 2:** `$SCRATCH poetry run pytest tests/test_imap_client.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement,** then replace the callers. `grep -rn "EmailClient(" src scripts` must show only `factory.py`.
- [ ] **Step 4:** Run the new tests, then the full suite — Expected: PASS, no new failures.
- [ ] **Step 5:** Commit `feat(gmail): use IMAP for app password accounts`.

---

### Task 5: API

**Files:**
- Modify: `backend/src/apis/routes/gmail_routes.py`, `backend/src/apis/schemas/gmail.py`
- Test: `backend/tests/test_gmail_app_password_routes.py`

**Interfaces — Consumes:** `ImapSession.check`, `save_app_password`, `open_mail_client`. **Produces:**

```
PUT /api/gmail/connections/{slot}/app-password  {"email": str, "app_password": secret} -> 204
GET /api/gmail/status  connections[].method: "oauth" | "app_password" | null
```

- [ ] **Step 1: Write failing tests** (`ImapSession.check` replaced):
  - `test_saves_after_a_successful_sign_in`: `"abcd efgh ijkl mnop"` and the `\xa0`-separated form are stored as `abcdefghijklmnop`.
  - `test_rejected_password_is_not_saved`: 400 with "Gmail did not accept this app password. It needs 2-Step Verification; accounts with Advanced Protection, or whose admin has blocked app passwords or IMAP, have to use Google sign-in below."; the previous connection is unchanged.
  - `test_unreachable_server_is_not_saved`: 503 "Could not reach Gmail. Try again."
  - `test_bad_input`: missing `@`, empty or non-ASCII password → 422.
  - `test_password_is_never_returned_or_logged`: responses (including the 422s) and captured logs contain neither the password nor `enc:v1:`.
  - `test_requires_sign_in`: 401.
  - `test_status_reports_the_method_and_checks_the_password`: a revoked password shows `needs_reconnect`.
- [ ] **Step 2:** `$SCRATCH poetry run pytest tests/test_gmail_app_password_routes.py -q` — Expected: FAIL (404).
- [ ] **Step 3: Implement** on the existing `NoEchoRoute` router; strip with `"".join(value.split())`; run IMAP calls with `asyncio.to_thread`. `_connection_status` uses `ensure_ready` for app password slots and the token check for the others.
- [ ] **Step 4:** Run the tests and `tests/test_gmail_routes.py` — Expected: PASS.
- [ ] **Step 5:** Commit `feat(api): connect Gmail with an app password`.

---

### Task 6: Settings screen

**Files:**
- Create: `frontend/src/components/settings/gmail-app-password-form.tsx`
- Modify: `gmail-connection.tsx`, `frontend/src/hooks/use-gmail-connection.ts`, `frontend/src/lib/api/client.ts`, `frontend/src/lib/types/index.ts`

**Interfaces — Consumes:** Task 5's routes. **Produces:** `saveGmailAppPassword(slot, email, app_password)`, `useSaveGmailAppPassword()`, `GmailConnection.method`.

- [ ] **Step 1:** Each slot card shows its state, then the app password form (email, password, "Connect"), then "Or sign in with Google". An unconnected slot shows the form open; a connected one hides it behind "Change". The Google OAuth client card moves under a closed "Google sign-in setup" section, open when a slot uses OAuth.
- [ ] **Step 2:** Beside the password field, exactly: "An app password gives full access to this mailbox. Marty only reads mail. You can revoke it in your Google account at any time." with a link to `https://myaccount.google.com/apppasswords`. The field is `type="password"`, `autoComplete="new-password"`, cleared after saving. A `needs_reconnect` app password slot says "Enter a new app password."
- [ ] **Step 3:** `cd frontend && npm ci && npx tsc --noEmit && npm run lint && npm run build` — Expected: no type or lint errors, build succeeds.
- [ ] **Step 4:** Run backend and frontend against the scratch database on spare ports, and check at phone and desktop width: unconnected, connected, rejected, and replace-Google-with-password. Screenshot for the maintainer.
- [ ] **Step 5:** Commit `feat(ui): app password form for Gmail`.

---

### Task 7: Docs and the real-mailbox comparison

**Files:**
- Create: `backend/scripts/compare_mail_readers.py`
- Modify: `docs/gmail-setup.md`, `README.md`

- [ ] **Step 1:** `docs/gmail-setup.md` leads with app passwords (turn on 2-Step Verification, create the password, paste it, who cannot use it, revoking it); Google sign-in follows. Under "Rolling back": disconnect app password accounts first, because the earlier version cannot start with them.
- [ ] **Step 2:** The script compares both readers over the last N days (default 60) for one slot. It reads the Google sign-in with plain `SELECT`s on the existing columns (the live database has no new column yet), takes the app password from `getpass`, saves nothing and writes nothing to the database. For each parser's senders and each account's statement sender it compares: ID sets, `subject, sender, date, body`, attachment names, sizes and SHA-256, Uber/Swiggy/merchant details, and parser output. It prints counts, message IDs and differing field names only, never content.
- [ ] **Step 3:** Test `test_compare_reports_field_names_only` for the pure comparison function with two dicts that differ in `body`.
- [ ] **Step 4:** Commit `docs: connect Gmail with an app password`.
- [ ] **Step 5 (needs the maintainer, before merge):** they create a temporary app password and type it into the script in their own terminal, never into chat. Expected: same ID sets and no differing fields; fix any difference with a failing test first. Then they revoke the password.
