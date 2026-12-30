# Battery database recovery

The `backup` service takes its first snapshot on startup, then another every 24 hours. It checks the latest verified timestamp on restart and retries failed attempts after a minute. Set `BACKUP_INTERVAL_HOURS` and `BACKUP_KEEP` to positive integers in `.env`. The default keeps seven completed snapshots, including manual ones. Rotation starts only after a new snapshot passes verification.

Snapshots live under `BACKUP_DIR` on the host, default `./backups`. Use a private location outside `uploads/`, ideally on a separate disk. The files are unencrypted. Keep an independent encrypted copy off the server and keep deployment credentials and code separately.

## What takes up space

Each recovery point contains a complete PostgreSQL dump, checksum manifest and browsable `uploads/` tree. On a filesystem supporting hard links, unchanged uploads share the previous snapshot's file data. The live files always remain separate. Removing an expired recovery point leaves the remaining ones usable. You can restore any single snapshot without its predecessors.

The service compares the live path, file identity, size and timestamps to skip rereading unchanged originals. For moved files and older snapshots it can reuse an upload by matching its SHA-256 checksum. New or changed data gets copied. The log and `verified.json` report how many files were `linked` and `copied`. If links are unavailable the service copies the files and verifies them normally. Repeated full copies therefore require additional space. On Linux, `du -sh ./backups` counts linked files once when measuring the whole folder.

Allow space for the distinct upload data in all retained snapshots, one database dump and manifest per snapshot, directory entries, and the next backup. Verification also needs room for a temporary PostgreSQL database and a temporary on-disk manifest index in Docker. Each check reads all the backed-up bytes, so verification time still grows with the archive.

**Treat snapshots as read-only.** Editing a hard-linked file in place damages every snapshot sharing it. A new backup will re-copy a damaged shared file if the original still matches the expected checksum. It leaves older copies untouched. For recovery, copy the chosen snapshot into a separate directory without linking to the backup store.

## Check a backup

Run from the repository directory. The last two commands create a fresh backup and repeat the restore check on the most recent snapshot.

```sh
docker compose ps backup
docker compose logs --tail 20 backup
docker compose run --rm --no-deps backup now
docker compose run --rm --no-deps backup verify
```

Append an exact UTC directory name to `verify` to check an older snapshot. Each check verifies SHA-256 checksums, restores `database.dump` to a temporary PostgreSQL cluster using a private local socket, and checks that every stored file reference exists and each indexed JSON header matches its file. The temporary server has no TCP listener or live database credentials. No MAT file is executed. Docker health indicates a missing, failed or overdue backup. Rechecking an older copy is independent of the current backup’s health.

The API finishes writing each pair before committing its database row. The service dumps the database first, then snapshots the append-only files. Files added during the copy may appear as unreferenced until the next snapshot. Older unreferenced files are also preserved. Avoid moving or changing originals during a backup. Only use completed snapshots with `verified.json`. Directories beginning with `.partial-` are incomplete. Both original snapshots with `checksums.json` and incremental snapshots with `checksums.jsonl` can be verified and restored with the current tool.

## Recover into a fresh environment

Use a **new checkout on an isolated recovery host**, with its own empty PostgreSQL volume and uploads directory. Never point it at the production volumes or the sole copy of a backup. The following commands use a Linux shell. The binary dump must remain intact.

1. Copy the chosen snapshot into `./backups/` in this checkout. Create a fresh `.env` from the example. Initially keep `DB_NAME` different from `battery_recovered`. Set `SNAP` to the chosen directory, for example `SNAP=./backups/20261230T001844193694Z`. Build the backup service and check the copy offline from the live database.

   ```sh
   docker compose build backup
   docker compose run --rm --no-deps backup verify "${SNAP##*/}"
   ```

2. After verification succeeds, start only the fresh database. Wait until `pg_isready` reports that it accepts connections.

   ```sh
   docker compose up -d db
   docker compose exec -T db sh -ec 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
   ```

3. Use a separate, empty database to avoid conflicting with tables created by `db/init.sql`. Stop on any error. The commands below assume the empty recovery checkout from step 1.

   ```sh
   docker compose exec -T db sh -ec 'createdb -U "$POSTGRES_USER" -T template0 battery_recovered'
   docker compose exec -T db sh -ec 'pg_restore --exit-on-error --single-transaction --no-owner --no-privileges -U "$POSTGRES_USER" -d battery_recovered' < "$SNAP/database.dump"
   docker compose exec -T db sh -ec 'psql -U "$POSTGRES_USER" -d battery_recovered -c "SELECT count(*) FROM file_pairs"'
   mkdir -p ./uploads
   cp -a "$SNAP/uploads/." ./uploads/
   ```

4. Compare the count to `pairs` in `verified.json`. Set `DB_NAME=battery_recovered` in the recovery checkout’s `.env`. Run `docker compose up -d --build api`, open the catalog and compare sample downloads against the backup. Keep the original deployment and backups intact until recovery is confirmed.

## Exercise backup behavior without live data

From the repository directory on Linux, run these tests in a network-isolated container using temporary synthetic data.

```sh
docker build -t battery-backup-test ./backup
docker run --rm --init --network none -v "$PWD/backup:/tests:ro" --entrypoint python3 battery-backup-test -B /tests/test_backup.py -v
```
