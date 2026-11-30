"""Consistent, private SQLite snapshots without stopping the application."""
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path


def create_snapshot(source, destination):
    source = Path(source).resolve(strict=True)
    destination = Path(destination).absolute()
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".snapshot-", dir=destination.parent)
    os.close(fd)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=30)) as src:
            with closing(sqlite3.connect(temporary)) as dst:
                src.backup(dst, pages=128, sleep=0.1)
                dst.commit()
                if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("SQLite snapshot integrity check failed")
        with open(temporary, "rb") as snapshot:
            os.fsync(snapshot.fileno())
        os.link(temporary, destination)
        return destination
    finally:
        os.unlink(temporary)
