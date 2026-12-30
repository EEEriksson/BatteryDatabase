"""Place immutable upload pairs together. Run the migration offline with --apply."""

import argparse
from contextlib import closing
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil


_TOKEN = re.compile(r"[0-9a-f]{32}")


def _names(directory, token):
    return directory / f"{token}_header.json", directory / f"{token}_data.bin"


def _paths(root, token, *, create):
    if not _TOKEN.fullmatch(token):
        raise ValueError("Invalid upload token")
    directory = root
    for component in ("", "pairs", token[:2], token[2]):
        directory /= component
        if directory.is_symlink():
            raise ValueError(f"Upload directory is a symbolic link: {directory}")
        if create:
            directory.mkdir(exist_ok=True, parents=not component)
    return _names(directory, token)


def pair_paths(root: Path, token: str) -> tuple[Path, Path]:
    """Split generated tokens across 4,096 buckets. Callers create files exclusively."""
    return _paths(root, token, create=True)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _check(source, target):
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Invalid upload source: {source}")
    if target.is_symlink() or not target.is_file():
        raise ValueError(f"Invalid upload destination: {target}")
    if not source.samefile(target) and _digest(source) != _digest(target):
        raise ValueError(f"Upload contents differ: {target}")


def _stage(source, target, apply):
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Invalid upload source: {source}")
    if target.is_symlink() or target.exists():
        # A previous attempt may have prepared the files before rolling back SQL.
        _check(source, target)
    elif apply:
        try:
            os.link(source, target)
        except OSError as exc:
            if exc.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.ENOSYS):
                raise
            with source.open("rb") as src, target.open("xb") as dst:
                try:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    dst.flush()
                    os.fsync(dst.fileno())
                except Exception:
                    dst.close()
                    target.unlink()
                    raise
        _check(source, target)


def organize(conn, root: Path, *, apply=False):
    """Keep the original paths valid until PostgreSQL confirms the entire commit."""
    old_dir = (root / "pairs").absolute()
    moved = set()
    count = 0
    with conn, conn.cursor() as updates, conn.cursor(name="organize_pairs") as rows:
        if apply:
            updates.execute("LOCK TABLE file_pairs IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        else:
            updates.execute("SET TRANSACTION READ ONLY")
        # Read only rows with direct children of pairs/, including partial references.
        pattern = r"(^|[/\\])pairs[/\\][0-9a-f]{32}_(header[.]json|data[.]bin)$"
        rows.execute("""SELECT pair_id, metadata_path, data_path FROM file_pairs
                        WHERE metadata_path ~ %s OR data_path ~ %s""", (pattern, pattern))
        for pair_id, metadata, data in rows:
            old = Path(metadata).absolute(), Path(data).absolute()
            if all(p.parent != old_dir for p in old):
                continue
            token = old[0].name[:32]
            if old != _names(old_dir, token):
                raise ValueError(f"Inconsistent generated upload paths for {pair_id}")
            new = _paths(root, token, create=apply)
            for source, target in zip(old, new):
                _stage(source, target, apply)
            if apply:
                updates.execute("""UPDATE file_pairs SET metadata_path=%s, data_path=%s
                                   WHERE pair_id=%s""", (str(new[0]), str(new[1]), pair_id))
                if updates.rowcount != 1:
                    raise RuntimeError(f"Could not update upload paths for {pair_id}")
                moved.add(token)
            count += 1

    # Never remove either copy on an ambiguous commit. A cleanup interruption
    # leaves harmless extra originals, never a broken database reference.
    for token in moved:
        new = _paths(root, token, create=False)
        for source, target in zip(_names(old_dir, token), new):
            _check(source, target)
            source.unlink()
    return count


def main():
    from app.database import get_db_connection

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Move pairs after stopping API and backups")
    args = parser.parse_args()
    with closing(get_db_connection()) as conn:
        count = organize(conn, Path(os.getenv("UPLOAD_DIR", "uploads")), apply=args.apply)
    print(f"{'Moved' if args.apply else 'Would move'} {count} upload pairs.")


if __name__ == "__main__":
    main()
