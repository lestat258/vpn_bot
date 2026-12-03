"""Durable source transaction. Services must be stopped by the trusted caller.

The caller holds the deployment lock, verifies the signed release, and keeps
application and transaction directories under the updater's exclusive control.
No database restoration, process execution, or service control occurs here.
"""
import json
import os
import stat
import tempfile
from pathlib import Path

from release_manifest import digest, parse, read_regular, require, source_path

MAX_PLAN = 256 * 1024


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data, mode=0o600, owner=None):
    path = Path(path)
    fd, temp = tempfile.mkstemp(prefix=".vpn4us-update-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if owner is not None and os.geteuid() == 0:
                os.fchown(stream.fileno(), *owner)
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def trusted_directory(path):
    path = Path(path)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022, "Untrusted directory: " + str(path))
    return path


def destination(app, relative):
    path = trusted_directory(app)
    parts = source_path(relative).parts
    for part in parts[:-1]:
        path = trusted_directory(path / part)
    path = path / parts[-1]
    require(not path.is_symlink(), "Installed symlink refused")
    return path


def metadata(path):
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and not mode & 0o7022 and info.st_nlink == 1, "Untrusted source file: " + str(path))
    return [mode, info.st_uid, info.st_gid]


def inspect_legacy_source(app, entry):
    """Only for a verified manifest, under both updater locks.

    Permit the two known historical group-writable modes on existing files.
    All parent directories must already be trusted. No chmod on an inode
    that another process might still have open for writing.
    """
    path=destination(app,entry["path"])
    if entry["before"] is None:
        require(not path.exists(), "New file already exists: " + entry["path"])
        return None
    info=path.lstat()
    mode=stat.S_IMODE(info.st_mode)
    require(stat.S_ISREG(info.st_mode) and info.st_uid==os.geteuid()
            and info.st_nlink==1, "Untrusted source file: "+entry["path"])
    if mode in (0o664,0o775):
        return (mode,info.st_uid,info.st_gid,info.st_dev,info.st_ino)
    metadata(path)
    return None


def normalize_verified_sources(app, manifest, changes, plan):
    """Replace only verified historical files with identical bytes and safe modes.

    All package entries and syntax must have passed validation before this
    function. This is a monotonic permissions repair, not a release install.
    An interrupted repair can be resumed; no unsafe mode is restored.
    """
    prepared=[]
    for entry,(name,old,new) in zip(manifest["files"],changes):
        require(name==entry["path"],"Unexpected repair entry")
        legacy=plan.get(name)
        if legacy is None:
            require(current(app,name)[0]==entry["before"],"Source drift: "+name)
            continue
        require(old is not None and digest(old)==entry["before"],"Unverified repair bytes: "+name)
        require(inspect_legacy_source(app,entry)==legacy,"Source metadata changed: "+name)
        require(digest(read_regular(app,name))==entry["before"],"Source drift: "+name)
        prepared.append((entry,old,legacy))
    for entry,old,legacy in prepared:
        name=entry["path"]
        require(inspect_legacy_source(app,entry)==legacy,"Source metadata changed: "+name)
        require(digest(read_regular(app,name))==entry["before"],"Source drift: "+name)
        path=destination(app,name)
        mode=legacy[0]&~0o020
        # The trusted parent prevents an unprivileged rename of the target.
        # Atomic replacement also detaches any pre-existing writable fd.
        atomic_write(path,old,mode,tuple(legacy[1:3]))
        require(current(app,name)==(entry["before"],[mode,*legacy[1:3]]),
                "Metadata repair verification failed: "+name)
    return len(prepared)


def current(app, path):
    target = destination(app, path)
    if not target.exists():
        return None, None
    meta = metadata(target)
    return digest(read_regular(app, path)), meta


def phase(transaction, value):
    atomic_write(Path(transaction) / "phase", (value + "\n").encode())


def read_phase(transaction):
    return read_regular(transaction, "phase", 32).decode().strip()


def prepare(app, state, manifest, changes):
    """Persist all rollback bytes and a plan before any application file changes."""
    app, state = trusted_directory(app), trusted_directory(state)
    manifest = parse(json.dumps(manifest).encode())
    require(len(changes) == len(manifest["files"]), "Incomplete changes")
    transaction = Path(tempfile.mkdtemp(prefix="release-", dir=state))
    records = []
    for index, (entry, change) in enumerate(zip(manifest["files"], changes)):
        path, old, new = change
        require(path == entry["path"] and digest(new) == entry["after"], "Unverified payload")
        require((None if old is None else digest(old)) == entry["before"], "Unverified backup")
        actual, meta = current(app, path)
        require(actual == entry["before"], "Source changed before backup")
        if old is not None:
            atomic_write(transaction / f"{index}.before", old)
        atomic_write(transaction / f"{index}.after", new)
        records.append({"path": path, "metadata": meta})
    plan = {"manifest": manifest, "records": records}
    atomic_write(transaction / "plan.json", json.dumps(plan, sort_keys=True).encode())
    phase(transaction, "prepared")
    sync_directory(state)
    return transaction


def load(transaction):
    transaction = trusted_directory(transaction)
    plan = json.loads(read_regular(transaction, "plan.json", MAX_PLAN))
    require(isinstance(plan, dict) and set(plan) == {"manifest", "records"}, "Invalid transaction")
    manifest = parse(json.dumps(plan["manifest"]).encode())
    records = plan["records"]
    require(isinstance(records, list) and len(records) == len(manifest["files"]), "Invalid records")
    result = []
    for index, (entry, record) in enumerate(zip(manifest["files"], records)):
        require(isinstance(record, dict) and set(record) == {"path", "metadata"}
                and record["path"] == entry["path"], "Invalid record")
        meta = record["metadata"]
        if entry["before"] is None:
            require(meta is None, "Unexpected metadata")
            old = None
        else:
            require(isinstance(meta, list) and len(meta) == 3 and
                    all(type(x) is int and x >= 0 for x in meta)
                    and meta[0] <= 0o777 and not meta[0] & 0o022
                    and meta[1] == os.geteuid(), "Invalid file metadata")
            old = read_regular(transaction, f"{index}.before")
            require(digest(old) == entry["before"], "Damaged backup")
        new = read_regular(transaction, f"{index}.after")
        require(digest(new) == entry["after"], "Damaged staged payload")
        result.append((entry, meta, old, new))
    return manifest, result


def apply(app, transaction):
    """Apply only a prepared transaction. An interruption leaves phase applying."""
    require(read_phase(transaction) == "prepared", "Transaction not prepared")
    _, records = load(transaction)
    for entry, meta, old, new in records:
        actual, actual_meta = current(app, entry["path"])
        require(actual == entry["before"] and actual_meta == meta, "Source drift")
    phase(transaction, "applying")
    for entry, meta, old, new in records:
        target = destination(app, entry["path"])
        atomic_write(target, new, meta[0] if meta else 0o644,
                     tuple(meta[1:]) if meta else None)
    for entry, _, _, _ in records:
        require(current(app, entry["path"])[0] == entry["after"], "Post-install mismatch")
    phase(transaction, "applied")


def commit(transaction):
    """Only call after independent service health checks succeed."""
    require(read_phase(transaction) == "applied", "Transaction not applied")
    phase(transaction, "committed")


def rollback(app, transaction):
    """Restore a partially applied or committed release; refuse later edits."""
    require(read_phase(transaction) in {"prepared", "applying", "applied", "committed", "rolling_back"},
            "Transaction not reversible")
    _, records = load(transaction)
    for entry, _, _, _ in records:
        actual, _ = current(app, entry["path"])
        require(actual in {entry["before"], entry["after"]}, "Later source change: " + entry["path"])
    phase(transaction, "rolling_back")
    for entry, meta, old, _ in reversed(records):
        target = destination(app, entry["path"])
        if old is None:
            if target.exists():
                target.unlink()
                sync_directory(target.parent)
        else:
            atomic_write(target, old, meta[0], tuple(meta[1:]))
    for entry, meta, _, _ in records:
        require(current(app, entry["path"]) == (entry["before"], meta), "Rollback mismatch")
    phase(transaction, "rolled_back")
