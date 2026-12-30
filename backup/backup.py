"""Keep independent PostgreSQL dumps and share unchanged upload bytes between snapshots."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time


ROOT = Path("/backups")
UPLOADS = Path("/app/uploads")
NAME = re.compile(r"[0-9]{8}T[0-9]{12}Z")
LEGACY = "battery-backup-v1"
FORMAT = "battery-backup-v2"
CHECK_PAIRS = """
    SELECT json_build_array(p.metadata_path, p.data_path, h.header)
    FROM public.file_pairs p LEFT JOIN public.test_headers h USING (pair_id)
"""


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def files(root):
    """Fail on unreadable directories, symlinks and special files."""
    if root.samefile(ROOT):
        raise ValueError("Keep BACKUP_DIR outside uploads")
    with os.scandir(root) as entries:
        for item in entries:
            path = Path(item.path)
            if item.is_dir(follow_symlinks=False):
                yield from files(path)
            elif item.is_file(follow_symlinks=False):
                yield path
            else:
                raise ValueError("Unexpected symbolic link or special file")


def manifest_rows(path, version):
    with path.open(encoding="utf-8") as src:
        if version == LEGACY:
            for key, sha in json.load(src).items():
                yield key, sha, None
        else:
            for line in src:
                yield json.loads(line)


def load_manifest(index, snapshot, checksum, version):
    path = snapshot / ("checksums.json" if version == LEGACY else "checksums.jsonl")
    if path.is_symlink() or digest(path) != checksum:
        raise ValueError("Checksum manifest changed")
    # SQLite's empty filename creates a private, disposable on-disk database.
    # Only the portable manifest goes in the backup, one row per file in v2.
    index.execute("""CREATE TABLE files (
        path TEXT PRIMARY KEY, sha TEXT NOT NULL, stamp TEXT,
        referenced INTEGER DEFAULT 0) WITHOUT ROWID""")
    index.executemany("INSERT INTO files(path, sha, stamp) VALUES (?, ?, ?)",
                      manifest_rows(path, version))


def link_previous(source, dest, key, stamp, previous, index):
    # Fast path for immutable uploads. A moved or changed file (or v1 without
    # stamps) needs a content match before we can reuse the previous bytes.
    row = index.execute("SELECT path, sha FROM files WHERE path=? AND stamp=?",
                        (key, stamp)).fetchone()
    if not row:
        row = index.execute("SELECT path, sha FROM files WHERE sha=? AND path!='database.dump' LIMIT 1",
                            (digest(source),)).fetchone()
    if not row:
        return None
    candidate = previous / row[0]
    if not candidate.is_relative_to(previous / "uploads") or ".." in candidate.parts:
        raise ValueError("Invalid previous file path")
    try:
        # Never link to the live tree. A missing previous file, unsupported
        # filesystem or exhausted link count simply requires a new copy.
        os.link(candidate, dest, follow_symlinks=False)
    except OSError:
        return None
    return row[1]


def copy_upload(source, dest):
    checksum = hashlib.sha256()
    with source.open("rb") as src, dest.open("xb") as dst:
        while chunk := src.read(1024 * 1024):
            dst.write(chunk)
            checksum.update(chunk)
    return checksum.hexdigest()


def capture(stage, latest):
    # Files are closed before commit and never edited by the API. A later upload
    # may add extra files but cannot remove a file needed by this DB snapshot.
    dump = stage / "database.dump"
    subprocess.run(
        ["pg_dump", "--no-password", "--format=custom", "--lock-wait-timeout=30s",
         "--file", dump],
        check=True, env={**os.environ, "PGCONNECT_TIMEOUT": "10"},
    )
    (stage / "uploads").mkdir()
    linked = 0
    with closing(sqlite3.connect("")) as index, (stage / "checksums.jsonl").open("x") as manifest:
        if latest:
            previous, record = latest
            try:
                load_manifest(index, previous, record["sha256"], record["format"])
                index.execute("CREATE INDEX content ON files(sha)")
            except (OSError, ValueError, sqlite3.Error):
                print("Previous manifest unavailable. Making a fresh copy.")
                latest = None
        print(json.dumps(["database.dump", digest(dump), None]), file=manifest)
        directory = stage / "uploads"
        for source in files(UPLOADS):
            key = str(Path("uploads") / source.relative_to(UPLOADS))
            dest = stage / key
            if directory != dest.parent:
                directory = dest.parent
                directory.mkdir(parents=True, exist_ok=True)
            st = source.stat()
            stamp = f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
            sha = link_previous(source, dest, key, stamp, previous, index) if latest else None
            if sha is None:
                sha = copy_upload(source, dest)
            else:
                linked += 1
            print(json.dumps([key, sha, stamp]), file=manifest)
    return linked


@contextmanager
def temporary_postgres():
    """Only pg_dump gets the live connection settings. Verification cannot use them."""
    with tempfile.TemporaryDirectory(prefix="restore-") as work:
        shutil.chown(work, "postgres", "postgres")
        env = {"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8", "PGHOST": work,
               "PGDATABASE": "postgres", "PGUSER": "postgres", "PGPORT": "5432"}
        options = dict(env=env, user="postgres", group="postgres", extra_groups=(), cwd=work)
        subprocess.run(["initdb", "-D", "data", "--no-sync", "--auth-local=trust",
                        "--auth-host=reject"], check=True, stdout=subprocess.DEVNULL, **options)
        ctl = ["pg_ctl", "-D", "data", "-w"]
        subprocess.run(ctl + ["-l", "postgres.log", "-o",
                              f"-F -c listen_addresses='' -k {work}", "start"],
                       check=True, stdout=subprocess.DEVNULL, **options)
        try:
            yield options
        finally:
            subprocess.run(ctl + ["-m", "immediate", "stop"], check=True,
                           stdout=subprocess.DEVNULL, **options)


def upload_key(value):
    path = Path(value)
    if ".." in path.parts:
        raise ValueError("Invalid upload reference")
    relative = path.relative_to(UPLOADS if path.is_absolute() else "uploads")
    return str(Path("uploads") / relative)


def check_pairs(snapshot, index, options):
    cmd = ["psql", "-XAtw", "-v", "ON_ERROR_STOP=1", "-v", "FETCH_COUNT=256",
           "-c", CHECK_PAIRS]
    pairs = 0
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, **options) as query:
        for line in query.stdout:
            metadata, data, header = json.loads(line)
            meta, raw = upload_key(metadata), upload_key(data)
            matched = index.execute("UPDATE files SET referenced=1 WHERE path IN (?, ?)", (meta, raw))
            if matched.rowcount != 2:
                raise ValueError("Restored database references a missing upload")
            stored = json.loads((snapshot / meta).read_bytes())
            # Legacy rows can predate test_headers.
            if not isinstance(stored, dict) or (header is not None and stored != header):
                raise ValueError("Stored header differs from the restored database")
            pairs += 1
        if query.wait() != 0:
            raise RuntimeError("Unable to read the restored file catalog")
    uploads, referenced = index.execute("SELECT count(*) - 1, sum(referenced) FROM files").fetchone()
    return {"pairs": pairs, "uploads": uploads, "unreferenced": uploads - referenced}


def verify(snapshot, expected_digest, version, *, creating=False):
    with closing(sqlite3.connect("")) as index:
        load_manifest(index, snapshot, expected_digest, version)
        return verify_contents(snapshot, index, creating)


def verify_contents(snapshot, index, creating):
    dump = snapshot / "database.dump"
    if dump.is_symlink() or (digest(dump),) != index.execute(
            "SELECT sha FROM files WHERE path='database.dump'").fetchone():
        raise ValueError("Database dump checksum mismatch")
    uploads = snapshot / "uploads"
    if uploads.is_symlink():
        raise ValueError("Unexpected symbolic link")
    count = 0
    recopied = 0
    for path in files(uploads):
        key = str(path.relative_to(snapshot))
        expected = index.execute("SELECT sha FROM files WHERE path=?", (key,)).fetchone()
        if (digest(path),) != expected:
            if not creating or not expected:
                raise ValueError("Upload checksum mismatch")
            # A damaged shared file must never be repaired in place. Detach
            # only this unpublished entry and require the expected digest.
            path.unlink()
            copy_upload(UPLOADS / path.relative_to(uploads), path)
            if (digest(path),) != expected:
                raise ValueError("Upload checksum mismatch")
            recopied += 1
        count += 1
    if count + 1 != index.execute("SELECT count(*) FROM files").fetchone()[0]:
        raise ValueError("Upload missing from snapshot")
    with temporary_postgres() as options:
        with dump.open("rb") as stream:
            subprocess.run(["pg_restore", "--no-password", "--exit-on-error",
                            "--no-owner", "--no-privileges", "--dbname=postgres"],
                           stdin=stream, check=True, **options)
        return {**check_pairs(snapshot, index, options), "recopied": recopied}


def completed():
    """Only published snapshots of this backup format qualify for retention."""
    for path in sorted(ROOT.iterdir(), reverse=True):
        if not NAME.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
            continue
        marker = path / "verified.json"
        if not marker.is_file() or marker.is_symlink():
            continue
        try:
            record = json.loads(marker.read_text())
        except ValueError:
            continue
        if (isinstance(record, dict) and record.get("format") in (LEGACY, FORMAT)
                and record.get("name") == path.name
                and isinstance(record.get("verified_at"), (int, float))
                and re.fullmatch(r"[a-f0-9]{64}", str(record.get("sha256")))):
            yield path, record


def backup(keep):
    name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    print(f"Starting backup {name}")
    stage = ROOT / (".partial-" + name)
    stage.mkdir()
    try:
        linked = capture(stage, next(completed(), None))
        checksum = digest(stage / "checksums.jsonl")
        counts = verify(stage, checksum, FORMAT, creating=True)
        counts["linked"] = max(0, linked - counts["recopied"])
        counts["copied"] = counts["uploads"] - counts["linked"]
        record = {"name": name, "format": FORMAT, "sha256": checksum,
                  "verified_at": time.time(), **counts}
        (stage / "verified.json").write_text(json.dumps(record))
        stage.rename(ROOT / name)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    print(f"Restored and verified {name} {counts}")
    previous = [p for p, _ in completed() if p.name != name]
    for old in previous[keep - 1:]:
        shutil.rmtree(old)


def run(action, name, interval, keep):
    failed = ROOT / ".failed"
    if action == "health":
        latest = next(completed(), None)
        if not latest or failed.exists() or time.time() > latest[1]["verified_at"] + interval + 3600:
            raise RuntimeError("Backup is missing, overdue or failed")
        return
    with (ROOT / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        latest = next(completed(), None)
        if action == "verify":
            chosen = next(((p, r) for p, r in completed() if not name or p.name == name), None)
            if not chosen:
                raise ValueError("No matching completed backup")
            snapshot, record = chosen
            try:
                counts = verify(snapshot, record["sha256"], record["format"])
            except Exception:
                if chosen == latest:
                    failed.touch()
                raise
            print(f"Restored and verified {snapshot.name} {counts}")
            return
        if (action == "schedule" and not failed.exists() and latest
                and time.time() < latest[1]["verified_at"] + interval):
            return
        try:
            backup(keep)
        except Exception:
            failed.touch()
            raise
        failed.unlink(missing_ok=True)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["schedule", "now", "verify", "health"])
    parser.add_argument("name", nargs="?", help="UTC snapshot name for verify, default latest")
    args = parser.parse_args()
    interval = int(os.getenv("BACKUP_INTERVAL_HOURS", "24")) * 3600
    keep = int(os.getenv("BACKUP_KEEP", "7"))
    if interval <= 0 or keep <= 0:
        parser.error("BACKUP_INTERVAL_HOURS and BACKUP_KEEP must be positive integers")
    if args.name and args.action != "verify":
        parser.error("Only verify accepts a snapshot name")
    while True:
        try:
            run(args.action, args.name, interval, keep)
        except Exception as exc:
            if args.action != "schedule":
                raise
            print(f"Backup failed ({exc}). Will retry in one minute.")
        if args.action != "schedule":
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
