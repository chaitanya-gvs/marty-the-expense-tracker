# Connecting Gmail

The app reads bank statement and alert emails from up to two Gmail accounts.
Connect each one under **Settings → Gmail**, in one of two ways:

| | App password | Google sign-in |
|---|---|---|
| Setup | A few minutes in your Google account | A Google Cloud project of your own |
| Access it grants | The whole mailbox (the app only reads) | Read-only |

`GOOGLE_*` credentials already in `.env` keep working. An account connected in
the app takes precedence over them for that slot.

## App password

1. Turn on [2-Step Verification](https://myaccount.google.com/signinoptions/two-step-verification)
   for the Google account.
2. Create an [app password](https://myaccount.google.com/apppasswords) and copy
   the 16 letters.
3. In **Settings → Gmail**, enter the address and the app password, then press
   **Connect**. The app signs in once to check before saving.

The app reads over IMAP and never changes anything in the mailbox. It stores the
password encrypted (see [Encryption key](#encryption-key)). Revoke it on the
same Google page at any time; changing your Google password also revokes it.

You cannot use an app password if the account has no 2-Step Verification, is in
Advanced Protection, or belongs to a work or school whose administrator blocks
app passwords or IMAP. Use Google sign-in instead. If the app says All Mail is
hidden, open Gmail's **Settings → Labels** and turn on **Show in IMAP** for it.

## Upgrading

If you are upgrading an installation that ran before Gmail could be connected
in the app, do this **before** restarting anything. This version needs a new
volume for the encryption key, which only a recreated container has.
`docker compose restart` keeps the old container. In production, add
`-f docker-compose.yml -f docker-compose.prod.yml` after `docker compose` in
every command.

1. Back up the database, somewhere outside the repository:

   ```bash
   docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > ~/marty-before-upgrade.sql
   ```

2. Rebuild and **recreate** the containers (never `restart`):

   ```bash
   docker compose up -d --build backend frontend
   ```

3. Confirm the backend started and the key is there:

   ```bash
   docker compose logs --tail 50 backend
   docker compose exec backend ls -l /app/data/master.key
   ```

   With `MARTY_SECRET_KEY` set there is no key file.

4. [Back up the key](#encryption-key), separately from the database.

The log names any account that has alert emails but no parser. Choose one for it
under **Settings → Accounts**. `docker compose down -v` deletes the key's volume
along with the database's.

### If you already ran `restart`

The old container has no volume for the key, so the new code in it refuses to
start rather than create one there, and logs
`Refusing to create an encryption key`. At that point the database has been
migrated, but no password has been encrypted and no key exists. Do step 1 if you
have not, then step 2; the backend carries on from there.

Going back to the old code instead needs the database downgraded first, or the
old backend will not start: follow
[Rolling back](#rolling-back-to-an-older-version).

If a `master.key` does exist in a container that has no volume for it, copy it
out **before** recreating the container:

```bash
docker compose cp backend:/app/data/master.key ~/master.key
```

After recreating, put it in the volume and restart:

```bash
docker compose cp ~/master.key backend:/app/data/master.key
docker compose run --rm -u root backend chown appuser:appgroup /app/data/master.key
docker compose restart backend
```

## Google sign-in

With this you use your own Google OAuth client, so your mail is only shared with
your own installation. The scope is
`https://www.googleapis.com/auth/gmail.readonly`.

### 1. Create the Google OAuth client

In the [Google Cloud console](https://console.cloud.google.com/):

1. Create a project (or pick one).
2. **APIs & Services → Library**: enable the **Gmail API**.
3. Set up the **OAuth consent screen** (also shown as **Google Auth platform**):
   choose **External** and fill in the app name and contact addresses.
4. Set the publishing status to **In production**. While it is **Testing**,
   refresh tokens expire after 7 days and you have to reconnect every week.
5. Add the scope `https://www.googleapis.com/auth/gmail.readonly`.
6. **Credentials → Create credentials → OAuth client ID**, type
   **Web application**. Under **Authorized redirect URIs** add the URI shown in
   the app under **Settings → Gmail**, exactly as written.

For a personal client you do not need Google's verification. During sign-in
Google warns that the app is unverified; choose **Advanced** to continue.

### 2. Connect in the app

1. Open **Settings → Gmail → Google sign-in setup** and save the client ID and
   client secret.
2. Press **Or sign in with Google** on the primary (and, optionally, secondary)
   account and approve read access.

A connect attempt is valid for 10 minutes and is forgotten if the backend
restarts.

### Redirect URI

Set `GMAIL_REDIRECT_URI` to choose where Google sends the browser after sign-in.
The default is `http://localhost:8000/api/gmail/callback`.

| How you run it | What to use |
|----------------|-------------|
| On your own computer | The default, with the setup under [On your own computer](#on-your-own-computer). |
| On a server with a domain and HTTPS | `https://your-domain.example/api/gmail/callback`. Also set `FRONTEND_URL` to the address you open the app at. |
| On a server without HTTPS | Keep the default. Google only accepts plain HTTP for localhost. |

In the last case, pressing the sign-in button shows a link to Google. After you approve,
the browser lands on a localhost page that does not load. Copy the whole address
from the address bar into **Paste the address your browser ended up on**. (If
something on your computer is already listening on port 8000, stop it first.)

#### On your own computer

A frontend opened at `http://localhost:3000` sends its API requests to its own
`/api`, which only reaches a backend through the rewrite in
[frontend/next.config.ts](../frontend/next.config.ts). Run the backend and
frontend from source (see the [README](../README.md#quick-start)) and:

1. In `next.config.ts`, point the rewrite's `destination` at your own backend:
   `http://localhost:8000/api/:path*`. Check this first: as shipped it points
   at a hosted deployment, and you would be changing that one's connections.
2. Keep `NEXT_PUBLIC_APP_ENV=development` in `frontend/.env.local`, which turns
   the rewrite on.
3. Restart `npm run dev`.

A plain `docker compose up` does not work at `http://localhost:3000` as shipped:
the frontend image is built without the rewrite, so `/api` requests there never
reach the backend.

## Encryption key

Gmail tokens and app passwords, the client secret saved in the app and
statement passwords are
encrypted in the database. The key is:

- `MARTY_SECRET_KEY`, if set; otherwise
- the file `master.key` in the data directory, created on first use
  (`backend/data/` on the host, the `marty_data` volume in Docker).

**Back the key up, separately from the database.** Without it the stored secrets
cannot be read, and you have to enter every one of them again. The backend
refuses to start with a key that does not match the data.

To copy the key out of Docker, to somewhere outside the repository:

```bash
docker compose cp backend:/app/data/master.key ~/master.key
```

Then move it to wherever you keep backups.

To set the key yourself before first use, generate one with:

```bash
python3 -c "import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
```

If a key file already exists and you switch to `MARTY_SECRET_KEY`, set it to the
contents of that file.

A backend run directly on the host and the Docker one that share a database
**must use the same `MARTY_SECRET_KEY`**. Each would otherwise create its own
`master.key` and be unable to read what the other saved.

With Docker, put `MARTY_SECRET_KEY` and `GMAIL_REDIRECT_URI` in the `.env` next
to `docker-compose.yml`. Leave a variable out rather than setting it to nothing.

### If the key file is damaged

An empty or truncated `master.key` stops the backend even when nothing is
encrypted yet. Restore it from your backup. If you have none, delete it, and if
anything had been encrypted with it, follow the next section too.

```bash
docker compose run --rm backend rm /app/data/master.key
```

Without Docker, delete `backend/data/master.key`.

### If the key is lost

Restore `master.key` or `MARTY_SECRET_KEY` if you can. If it is gone, the
encrypted values cannot be recovered; clear them so the backend starts, then
enter them again. Back up the database first.

```bash
docker compose stop backend
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 --single-transaction' <<'SQL'
DELETE FROM gmail_connections;
DELETE FROM app_settings WHERE key IN ('gmail_client_id', 'gmail_client_secret');
UPDATE accounts SET statement_password = '' WHERE starts_with(statement_password, 'enc:v1:');
SQL
docker compose start backend
```

Without Docker, stop the backend and run the same three statements with `psql`.
If `MARTY_SECRET_KEY` is set to a wrong or malformed value, remove it or replace
it with a new one before starting.

Then enter again:

- the OAuth client ID and secret under **Settings → Gmail** (unless they come
  from `.env`);
- each Gmail connection made in the app;
- each account's statement password under **Settings → Accounts**.

## Rolling back to an older version

To go back only to the version before app passwords, run this **with the new
code still checked out**, then check out the old version and rebuild. Accounts
connected with an app password are disconnected:

```bash
docker compose stop backend
docker compose run --rm backend alembic downgrade s4t5u6v7w8x9
```

To go back further, to before Gmail could be connected in the app:

Older code cannot read encrypted statement passwords. Decrypt them and downgrade
the database **while the new code is still checked out**, because the commands
run from the backend image (`scripts/` is not bind-mounted, so build it first):

```bash
docker compose stop backend
docker compose build backend
docker compose run --rm backend python scripts/decrypt_statement_passwords.py
docker compose run --rm backend alembic downgrade o0p1q2r3s4t5
```

Then check out the old version, rebuild and start it. Do not start the new
backend in between: it would encrypt the passwords and migrate again. Gmail
accounts connected in the app are removed by the downgrade; the old version uses
the `GOOGLE_*` credentials.

In production, use both compose files in every command:
`docker compose -f docker-compose.yml -f docker-compose.prod.yml ...`
