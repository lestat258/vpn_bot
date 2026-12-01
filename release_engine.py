"""Independent source-release orchestrator. Root-controlled inputs only.

This module deliberately does not download packages, accept Telegram commands,
run package scripts, migrate a database, or restore live payment data.
"""
import contextlib
import fcntl
import json
import os
import re
import sqlite3
import time
from pathlib import Path

import release_transaction as tx
from release_manifest import require, read_regular, verify, SHA40

TRANSACTION_NAME = re.compile(r"release-[A-Za-z0-9_]+")


@contextlib.contextmanager
def locked(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def backup_database(source, destination):
    """SQLite online backup of the stopped application's database, never a restore."""
    source, destination = Path(source), Path(destination)
    require(source.is_file() and not source.is_symlink(), "Invalid database")
    require(not destination.exists() and not destination.is_symlink(), "Backup already exists")
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with contextlib.closing(sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as src:
        with contextlib.closing(sqlite3.connect(destination, timeout=5)) as dst:
            src.backup(dst)
            require(dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Database backup failed")
    with destination.open("rb") as stream:
        os.fsync(stream.fileno())
    tx.sync_directory(destination.parent)


class Engine:
    """Called under a deployment lock; service adapter is trusted, never package code."""
    def __init__(self, *, app, state, db, public_key, channel, services, lock_path):
        self.app, self.state = tx.trusted_directory(app), tx.trusted_directory(state)
        self.db, self.public_key = Path(db), Path(public_key)
        self.channel, self.services, self.lock_path = channel, services, Path(lock_path)
        self.marker = self.state / "installed-revision"
        self.pending = self.state / "operation.json"
        self.last = self.state / "last-transaction"

    def revision(self):
        value = read_regular(self.state, self.marker.name, 64).decode().strip()
        require(SHA40.fullmatch(value), "Invalid installed revision")
        return value

    def write_revision(self, value):
        require(SHA40.fullmatch(value), "Invalid revision")
        tx.atomic_write(self.marker, (value + "\n").encode(), 0o644)

    def lookup(self, name):
        require(isinstance(name, str) and TRANSACTION_NAME.fullmatch(name), "Invalid transaction name")
        return tx.trusted_directory(self.state / name)

    def pending_record(self):
        data = json.loads(read_regular(self.state, self.pending.name, 2048))
        require(isinstance(data, dict) and set(data) == {"transaction", "action"}
                and data["action"] in ("install", "rollback"), "Invalid recovery record")
        return self.lookup(data["transaction"]), data["action"]

    def record(self, transaction, action):
        require(not self.pending.exists() and not self.pending.is_symlink(), "Recovery required")
        tx.atomic_write(self.pending, json.dumps({"transaction": transaction.name, "action": action}).encode())

    def clear(self, path):
        if path.exists():
            path.unlink()
            tx.sync_directory(self.state)

    def refuse_pending(self):
        require(not self.pending.exists() and not self.pending.is_symlink(), "Recovery required")

    def check_sources(self, transaction, field):
        _, records = tx.load(transaction)
        for entry, _, _, _ in records:
            require(tx.current(self.app, entry["path"])[0] == entry[field],
                    "Source drift: " + entry["path"])

    def restore(self, transaction, action):
        """Recover interrupted install or finish rollback; never restore database."""
        manifest, _ = tx.load(transaction)
        require(manifest["channel"] == self.channel, "Wrong recovery channel")
        require(self.revision() in (manifest["base"], manifest["target"]), "Revision drift")
        self.services.stop()
        if tx.read_phase(transaction) != "rolled_back":
            tx.rollback(self.app, transaction)
        else:
            self.check_sources(transaction, "before")
        self.services.invalidate_cache(manifest)
        self.services.start()
        self.services.health()
        self.write_revision(manifest["base"])
        # If interrupted install already changed the last pointer, remove it.
        if self.last.exists() and read_regular(self.state, self.last.name, 200).decode().strip() == transaction.name:
            self.clear(self.last)
        self.clear(self.pending)

    def install(self, package, candidate):
        with locked(self.lock_path):
            self.refuse_pending()
            self.services.preflight()
            installed = self.revision()
            manifest, changes = verify(package, self.public_key, self.app, channel=self.channel,
                                       installed=installed, candidate=candidate)
            for path, _, new in changes:
                if path.endswith(".py"):
                    compile(new, path, "exec")
            transaction = tx.prepare(self.app, self.state, manifest, changes)
            self.record(transaction, "install")
            try:
                self.services.stop()
                backup_database(self.db, transaction / "database.before.db")
                tx.apply(self.app, transaction)
                self.services.invalidate_cache(manifest)
                self.services.start()
                self.services.health()
                tx.commit(transaction)
                self.write_revision(candidate)
                tx.atomic_write(self.last, (transaction.name + "\n").encode())
                self.clear(self.pending)
            except Exception:
                # A failed recovery keeps the durable record for the next run.
                self.restore(transaction, "install")
                raise
            return transaction

    def rollback(self, expected):
        with locked(self.lock_path):
            self.refuse_pending()
            self.services.preflight()
            require(self.revision() == expected, "Installed revision changed")
            transaction = self.lookup(read_regular(self.state, self.last.name, 200).decode().strip())
            manifest, _ = tx.load(transaction)
            require(manifest["target"] == expected and manifest["channel"] == self.channel
                    and tx.read_phase(transaction) == "committed", "No matching committed release")
            self.check_sources(transaction, "after")
            self.record(transaction, "rollback")
            self.restore(transaction, "rollback")
            return transaction

    def recover(self):
        with locked(self.lock_path):
            transaction, action = self.pending_record()
            self.restore(transaction, action)
            return transaction
