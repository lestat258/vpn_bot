"""Explicit local panel database backup/verification; not a bot API or root service.

Install under a dedicated operator account with read access to the exact panel DB.
No panel discovery, remote SSH, restore-in-place, permission grants or service changes.
The caller supplies the known DB path and a separate encryption key.
"""
import argparse
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
import re
from uuid import uuid4

from db_snapshot import create_snapshot
from backup_crypto import encrypt_snapshot,decrypt_snapshot


def panel_snapshot(source,directory,key,*,label):
    if not re.fullmatch(r"(test|production)-[a-z0-9][a-z0-9_-]{0,40}",label):
        raise ValueError("Explicit environment and panel label required")
    source=Path(source)
    directory=Path(directory)
    key=Path(key)
    if not source.is_absolute() or source.is_symlink() or not source.is_file():
        raise ValueError("Explicit regular local database required")
    if not key.is_absolute() or key.is_symlink() or not key.is_file() or key.stat().st_mode&0o077:
        raise ValueError("Private backup key required")
    if not directory.is_absolute() or directory.is_symlink():
        raise ValueError("Explicit private backup directory required")
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if directory.stat().st_mode&0o077 or directory.stat().st_uid!=os.getuid():
        raise ValueError("Private operator-owned backup directory required")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        tmp=Path(tmp)
        snapshot=create_snapshot(source,tmp/"panel.db")
        with closing(sqlite3.connect(snapshot.as_uri()+"?mode=ro",uri=True)) as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            # 3X-UI SQLite schema: an explicit panel snapshot is not the bot DB.
            if not {"inbounds","settings"}.issubset(tables):
                raise ValueError("Expected 3X-UI database tables not found")
        encrypted=encrypt_snapshot(snapshot,tmp/"panel.enc",key)
        restored=decrypt_snapshot(encrypted,tmp/"verify.db",key)
        with closing(sqlite3.connect(restored.as_uri()+"?mode=ro",uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:
                raise RuntimeError("Panel backup verification failed")
        if restored.read_bytes()!=snapshot.read_bytes():
            raise RuntimeError("Panel backup round trip differs")
        stamp=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive=directory/f"panel-{label}-{stamp}-{uuid4().hex[:8]}.enc"
        os.link(encrypted,archive)
        fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return archive


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source",required=True)
    parser.add_argument("--directory",required=True)
    parser.add_argument("--key",required=True)
    parser.add_argument("--label",required=True)
    args=parser.parse_args()
    print(panel_snapshot(args.source,args.directory,args.key,label=args.label).name)


if __name__=="__main__":
    main()
