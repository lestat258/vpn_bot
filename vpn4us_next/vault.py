"""One private directory per installation. Writers serialize across processes."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

STATE = b"VPN4US-STATE-1\0"
ARCHIVE = b"VPN4US-ARCHIVE-1\0"
MAX_SIZE = 64 * 1024 * 1024


def require(condition, code="INVALID_STATE"):
    if not condition:
        raise ValueError(code)


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def now():
    return time.time_ns() // 1_000_000


def write(path, data, *, replace=False):
    path = Path(path)
    require(len(data) <= MAX_SIZE, "SIZE_LIMIT")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            if replace:
                os.replace(tmp, path)
            else:
                os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read(path, private=True):
    with open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as src:
        info = os.fstat(src.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= MAX_SIZE)
        if private:
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "PRIVATE_FILE_REQUIRED")
        data = src.read(MAX_SIZE + 1)
        require(len(data) <= MAX_SIZE)
        return data


def seal(data, key, header):
    require(len(key) == 32)
    nonce = secrets.token_bytes(12)
    return header + nonce + AESGCM(key).encrypt(nonce, canonical(data), header)


def unseal(blob, key, header):
    require(len(key) == 32 and blob.startswith(header), "WRONG_FORMAT")
    body = blob[len(header):]
    return json.loads(AESGCM(key).decrypt(body[:12], body[12:], header))


class Vault:
    def __init__(self, path):
        self.home = Path(path)
        self.file = self.home / "service.enc"

    def initialize(self, data):
        self.home.mkdir(mode=0o700)
        key = secrets.token_bytes(32)
        write(self.home / "local.key", key)
        write(self.file, seal(data, key, STATE))

    @contextmanager
    def locked(self, exclusive=True):
        fd = os.open(self.home, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "PRIVATE_HOME_REQUIRED")
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            self.key = read(self.home / "local.key")
            self.data = unseal(read(self.file), self.key, STATE)
            yield self
        finally:
            os.close(fd)

    def commit(self):
        write(self.file, seal(self.data, self.key, STATE), replace=True)

    def backup(self, destination, keyfile, validate):
        key = read(keyfile)
        require(key != self.key and not Path(destination).resolve().is_relative_to(self.home.resolve()))
        validate(self.data)
        envelope = dict(version=1, taken=now(), data=self.data)
        write(destination, seal(envelope, key, ARCHIVE))
        recovered = unpack(destination, keyfile, validate)
        require(canonical(recovered) == canonical(envelope), "VERIFY_BACKUP")


def unpack(source, keyfile, validate):
    obj = unseal(read(source, private=False), read(keyfile), ARCHIVE)
    require(obj["version"] == 1 and 0 < obj["taken"] <= now(), "INCOMPATIBLE")
    validate(obj["data"])
    return obj
