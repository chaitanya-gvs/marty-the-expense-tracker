# Statement storage

Marty keeps the unlocked statement PDFs and the CSVs extracted from them. They
go either to a folder on your server or to a Google Cloud Storage bucket.

## On your server (default)

With nothing configured, files are kept in `data/files` inside the backend's
data volume (`marty_data`), next to the encryption key. No Google Cloud project
is needed.

**They exist only on that server.** Back them up together with the database:

```bash
make backup
```

This also writes `backups/files-<date>.tar.gz`. It holds your statements without
passwords, so keep it private, and copy it off the server. It does not contain
the encryption key (see [the encryption key](gmail-setup.md#encryption-key)).

To restore an archive into a running install:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T backend tar -C /app/data -xzf - < backups/files-DATE.tar.gz
```

The files live as long as the volume does: removing the Docker volumes removes
them.

## In a Google Cloud bucket

1. Create a bucket and a service account that can read and write it.
2. Save its key as `backend/configs/secrets/gcs_service_account_key.json`,
   readable by the backend container.
3. Set `GOOGLE_CLOUD_PROJECT_ID` and `GOOGLE_CLOUD_BUCKET_NAME` in `.env`, and
   rebuild.

## Choosing

`STORAGE_BACKEND` is `auto` by default: the bucket if both values above are set,
otherwise the server. `local` or `gcs` force one. If only one of the two values
is set, the backend refuses to start, so that files are never split between
the two. The backend logs which one it uses when it starts.

Changing the backend **moves no files**. Statements stored before the change
cannot be opened until you copy them across yourself; names are the same in
both places.
