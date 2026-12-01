"""Authenticated encryption using a dedicated, externally provisioned key."""
import os
from pathlib import Path
from cryptography.fernet import Fernet


def encrypt_snapshot(snapshot, destination, key_file):
    key = Path(key_file).read_bytes().strip()
    cipher = Fernet(key)
    payload = cipher.encrypt(Path(snapshot).read_bytes())
    destination = Path(destination)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return destination


def decrypt_snapshot(archive, destination, key_file):
    cipher = Fernet(Path(key_file).read_bytes().strip())
    payload = cipher.decrypt(Path(archive).read_bytes())
    destination = Path(destination)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return destination
