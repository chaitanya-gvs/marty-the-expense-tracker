# Local storage and Gmail app passwords

Status: approved, 2026-12-29

## Intent and why

Someone who self-hosts Marty should be able to set it up without creating a Google Cloud project. Today they need one twice: for Gmail sign-in and for statement storage.

## Goals

- A new install stores statements and CSVs on its own disk.
- A new user connects Gmail with an app password. This is what Settings offers first.
- The maintainer's install behaves as before, with the same deploy command.

## Non-goals

- Mail providers other than Gmail.
- Moving files between local disk and a bucket.
- Removing Google sign-in or Google Cloud Storage.
- The other release chores (default user names, first-run setup, license).

## Anti-goals

- An existing bucket user silently starting to write to local disk, splitting their files.
- Marty changing anything in a mailbox: no flags set, nothing moved, sent or deleted.
- Mail that was already ingested being ingested again after changing connection method.

## Approaches considered

| Choice | Options | Picked |
|---|---|---|
| Sign-in for new users | App password first; Google sign-in first with app password as an extra | App password first |
| Reading mail with an app password | A second reader over IMAP beside the API reader; move everyone to IMAP | A second reader. Moving everyone would give up read-only Google sign-in |
| Delivery | Storage then app passwords, two pull requests; one pull request | Two, storage first |

## Part 1: local storage (first pull request)

- **Choosing the backend.** `STORAGE_BACKEND` is `auto` (default), `local` or `gcs`. `auto` means `gcs` when both the project ID and bucket name are set, and `local` when neither is. One without the other is an error at startup, as is `gcs` without both. Empty values count as unset. The backend in use is logged at startup.
- **Same interface, same keys.** Both backends offer the operations callers use today. A file has the same key in either (`2026-11/unlocked_statements/…`), so stored paths and callers do not care which is in use. Listing matches a string prefix, not a folder.
- **Where files live.** `DATA_DIR/files`, on the existing `marty_data` volume. A key that would resolve outside that folder is refused. A file is written under a temporary name and then renamed, so a half-written file is never read.
- **Production compose.** It mounts three credential files that a new user does not have. They become one read-only mount of `backend/configs/secrets/`, which works when the folder is empty. It is mounted outside the app's `configs/`, at `/run/marty-secrets`, so that an `.env` file in that folder does not start being read in production. The three credential paths point there. The backend must be able to read the files, as now.
- **`.env.example`.** The project ID and bucket name are blanked. As filled in today they would send a new user to a bucket that is not theirs.
- **Backups.** A `make` target archives `DATA_DIR/files` to the host, and `make backup` runs it with the database backup. The encryption key is not in the archive. The docs say the files are only on this server until copied elsewhere.
- **Wording.** Text a user sees says "storage", not "GCS" or "cloud". Internal names stay.
- **Scripts** that read the bucket use whichever backend is configured.

## Part 2: Gmail app passwords (second pull request)

- **Settings.** For each of the two Gmail slots: email address and app password. Spaces are removed. Marty signs in once to test before saving. Google sign-in stays available below it.
- **Warning, shown beside the field.** An app password gives full access to the mailbox. Marty only reads. It can be revoked in the Google account at any time.
- **Storage of the secret.** Encrypted like the refresh token, never returned by the API or logged.
- **One method per slot.** Saving one replaces the other. An existing Google sign-in is untouched unless the user replaces it.
- **The IMAP reader** offers the same methods as today's mail client, and returns the same shapes, so parsers and routes do not change.
  - Opens "All Mail" read-only, found by its `\All` flag because its name is translated, and fetches without marking anything read.
  - Searches with [`X-GM-RAW`](https://developers.google.com/workspace/gmail/imap/imap-extensions), which takes the same query text as the Gmail web page, including non-English text.
  - Uses `X-GM-MSGID` and `X-GM-THRID`, written in hex, as message and thread IDs. These match the API's IDs, so stored IDs and duplicate checks carry over.
- **Failures.** A rejected password marks the connection "needs reconnect". A network error does not. A failed listing raises, so that the last-processed time does not move past mail that was never read.
- **Who cannot use it.** Accounts without 2-Step Verification, with Advanced Protection, or whose work or school admin has blocked IMAP or app passwords. The sign-in error says so and points to Google sign-in.

## Testing

- Storage: the same tests run against the local backend and a stand-in bucket.
- IMAP: a fake server with sample messages (plain, HTML, attachments, several character sets). Body text and attachments must come out as the API reader gives them for the same message.
- Before merging part 2: on a real mailbox, run both readers over the same recent mail and compare parsed results. This needs a temporary app password from the maintainer, revoked afterwards.

## Left to the builder

- How the two backends and two readers are split into files.
- The database change for storing an app password.
- How IMAP connections are reused within a run.

## My calls (not yet agreed)

- Local files share the `marty_data` volume with the encryption key, in their own folder, rather than a new volume.
- A half-configured bucket stops startup instead of falling back to local disk.
- Saving an app password replaces a Google sign-in on that slot.
- Files are not moved between backends, and the docs say so.
- Testing app passwords uses a temporary one on the maintainer's mailbox.
